"""Shared paths, result type and subprocess helpers for the coverage driver."""

from __future__ import annotations

import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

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
