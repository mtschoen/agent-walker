"""Shared paths, result type and subprocess helpers for the coverage driver."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import os
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

try:
    import pwd
except ImportError:
    pwd = None

from process_safe import ProcessResult, ProcessTimeout, run_captured

from coverage_schedule import phase, warn

ROOT = Path(__file__).resolve().parent.parent
RUST_DIR = ROOT / "rust"
CPP_DIR = ROOT / "cpp"
GO_DIR = ROOT / "go"
ZIG_DIR = ROOT / "zig"
COVERAGE_DIR = ROOT / "coverage"
CONFORMANCE = ROOT / "shared" / "conformance.py"
REPORT = ROOT / "TEST-REPORT.md"
SUMMARY = COVERAGE_DIR / "summary.json"  # machine-readable sidecar for CI

ALL_LANGS = ["rust", "cpp", "go", "zig"]


@dataclass
class Result:
    lang: str
    metric: str  # "lines" | "statements"
    covered: int
    total: int
    files: list[tuple[str, int, int]] = field(
        default_factory=list
    )  # (name, covered, total)
    conformance_ok: bool = False
    conformance_passed: int = 0
    conformance_failed: int = 0
    note: str = ""
    conformance_ran: bool | None = None
    unit_ran: bool | None = None
    unit_ok: bool | None = None

    @property
    def percent(self) -> float:
        return 100.0 * self.covered / self.total if self.total else 0.0

    @property
    def uncovered(self) -> int:
        return self.total - self.covered

    @property
    def tests_failed(self) -> bool:
        if self.conformance_ran is True and not self.conformance_ok:
            return True
        if self.unit_ran is True and self.unit_ok is False:
            return True
        if self.total > 0 and not self.conformance_ok:
            return True
        if self.conformance_failed > 0:
            return True
        return self.note.startswith("collection error")


# Backstop, not a tight budget: builds (cargo/cmake/zig) and the conformance
# harness they chain into can legitimately run for minutes. This only exists
# so a genuine hang (e.g. a wedged walker subprocess inside conformance.py's
# own run_captured calls, or a stuck compiler) fails in a bounded time instead
# of wedging the coverage run forever.
DEFAULT_RUN_TIMEOUT_SECONDS = 1800


def run(
    cmd,
    *,
    cwd=None,
    env=None,
    check=True,
    capture=True,
    timeout=DEFAULT_RUN_TIMEOUT_SECONDS,
) -> ProcessResult:
    assert capture, "coverage.run() only supports capture=True (no caller passes False)"
    return run_captured(
        cmd,
        cwd=cwd,
        env=env,
        check=check,
        timeout=timeout,
        encoding="utf-8",
    )


# Set by coverage.py --junit-dir; each language's conformance run writes there.
JUNIT_DIRECTORY_ENV = "WALKER_CONFORMANCE_JUNIT_DIR"


def run_conformance(lang: str, env: dict) -> tuple[bool, int, int]:
    """Run conformance.py for one language with `env`; return (ok, passed, failed)."""
    command = [sys.executable, str(CONFORMANCE), lang]
    junit_directory = env.get(JUNIT_DIRECTORY_ENV)
    if junit_directory:
        junit_path = Path(junit_directory) / f"conformance-{lang}.junit.xml"
        command += ["--junit-xml", str(junit_path)]
    with phase("run conformance"):
        try:
            proc = run(
                command,
                cwd=ROOT,
                env=env,
                check=False,
            )
        except ProcessTimeout as error:
            # Keep the child's partial output (walker hang diagnostics).
            proc = ProcessResult(
                -1, error.stdout, f"{error.stderr}\nparent guard: {error}\n"
            )
    out = proc.stdout + proc.stderr
    passed = out.count(" OK ") + out.count(" OK\n")
    failed = sum(out.count(tok) for tok in ("FAIL", "MISMATCH"))
    skip_re = rf"^\s*\[\s*{re.escape(lang)}\]\s+SKIP\b"
    skipped = re.search(skip_re, out, re.MULTILINE) is not None
    ok = proc.returncode == 0 and not skipped
    if skipped:
        failed = max(failed, 1)
    if not ok:
        reason = (
            "reported SKIP for selected binary"
            if skipped
            else f"FAILED (exit {proc.returncode})"
        )
        warn(f"\n[coverage] conformance({lang}) {reason}:")
        lines = out.splitlines()
        first_hang = next((line for line in lines if "HANG GUARD FAIL" in line), None)
        if first_hang is not None:
            warn(first_hang)
        warn("\n".join(lines[-25:]))
    return ok, passed, failed


def git_describe() -> tuple[str, str]:
    short = run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, check=False
    ).stdout.strip()
    branch = run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, check=False
    ).stdout.strip()
    return short or "unknown", branch or "unknown"


def have(tool: str) -> bool:
    return shutil.which(tool) is not None


UNPRIV_STAGE_DIR_ENV = "WALKER_UNPRIV_STAGE_DIR"


def should_drop_privileges(*, is_windows: bool | None = None) -> bool:
    """Return True when running as root on POSIX so permission tests can run unprivileged."""
    windows = (os.name == "nt") if is_windows is None else is_windows
    if windows:
        return False
    geteuid = getattr(os, "geteuid", None)
    return callable(geteuid) and geteuid() == 0


def resolve_unprivileged_ids() -> tuple[int, int]:
    """Return a non-root (uid, gid) pair, preferring the nobody account."""
    if pwd is not None:
        try:
            entry = pwd.getpwnam("nobody")
        except KeyError:
            entry = None
        if entry is not None and entry.pw_uid != 0:
            return entry.pw_uid, entry.pw_gid
    return 65534, 65534


def _unprivileged_temp_root() -> str:
    tmp = Path("/tmp")
    try:
        st = tmp.stat()
    except OSError:
        st = None
    if st is not None and stat.S_ISDIR(st.st_mode) and (st.st_mode & stat.S_IXOTH):
        return str(tmp)
    return tempfile.gettempdir()


@contextmanager
def unprivileged_exec_context() -> Iterator[tuple[Path, int, int]]:
    """Create a 0755 staging directory for unprivileged test binaries and clean it up."""
    uid, gid = resolve_unprivileged_ids()
    stage_dir = Path(
        tempfile.mkdtemp(prefix="walker-unpriv-", dir=_unprivileged_temp_root())
    )
    os.chmod(stage_dir, 0o755)
    try:
        yield stage_dir, uid, gid
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def unprivileged_command_prefix(python_executable: str) -> list[str]:
    """Command prefix that stages a binary, drops root privileges, and execs it."""
    return [python_executable, str(Path(__file__).resolve()), "--exec-unprivileged"]


def exec_unprivileged(binary: str, args: Sequence[str]) -> None:
    """Copy binary into the staging dir, drop to nobody, and execv the staged copy."""
    stage_raw = os.environ.get(UNPRIV_STAGE_DIR_ENV, "")
    stage_root = Path(stage_raw) if stage_raw else None
    if stage_root is None or not stage_root.is_dir():
        raise RuntimeError(
            f"{UNPRIV_STAGE_DIR_ENV} must point to an existing directory"
        )
    uid, gid = resolve_unprivileged_ids()
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=str(stage_root)))
    os.chmod(run_dir, 0o755)
    staged_binary = run_dir / Path(binary).name
    shutil.copy2(binary, staged_binary)
    os.chmod(staged_binary, 0o755)
    child_tmp = run_dir / "tmp"
    child_tmp.mkdir(mode=0o700)
    os.chmod(child_tmp, 0o700)
    os.chown(child_tmp, uid, gid)
    tmp_str = str(child_tmp)
    for key in ("TMPDIR", "TEMP", "TMP", "HOME"):
        os.environ[key] = tmp_str
    os.chdir(child_tmp)
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if os.geteuid() == 0:
        raise RuntimeError("failed to drop root privileges (euid is still 0)")
    os.execv(str(staged_binary), [str(staged_binary), *args])


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "--exec-unprivileged":
        sys.stderr.write(
            "usage: coverage_common.py --exec-unprivileged <binary> [args...]\n"
        )
        raise SystemExit(2)
    try:
        exec_unprivileged(sys.argv[2], sys.argv[3:])
    except Exception as exc:
        sys.stderr.write(f"exec-unprivileged failed: {exc}\n")
        raise SystemExit(1)
