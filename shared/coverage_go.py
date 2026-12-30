"""Go collector: integration coverage via go build -cover."""

from __future__ import annotations

from contextlib import nullcontext
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from coverage_common import (
    GO_DIR,
    JUNIT_DIRECTORY_ENV,
    UNPRIV_STAGE_DIR_ENV,
    Result,
    have,
    run,
    run_conformance,
    should_drop_privileges,
    unprivileged_command_prefix,
    unprivileged_exec_context,
)
from coverage_schedule import phase, say, warn
from native_junit import disallowed_go_skips, go_cases, go_output_text, write_report


def json_flags(env: dict[str, str]) -> list[str]:
    """``-json`` only when timings are wanted: it is where the times come from."""
    return ["-json"] if env.get(JUNIT_DIRECTORY_ENV) else []


def _prepare_unit_covdir(
    unpriv: tuple[Path, int, int] | None, env: dict[str, str]
) -> tuple[Path, dict[str, str], list[str]]:
    test_env = dict(env)
    if unpriv is not None:
        stage_dir, uid, gid = unpriv
        unitdir = stage_dir / "covdata-unit"
        unitdir.mkdir(mode=0o700)
        os.chmod(unitdir, 0o700)
        os.chown(unitdir, uid, gid)
        test_env[UNPRIV_STAGE_DIR_ENV] = str(stage_dir)
        exec_flags = ["-exec", shlex.join(unprivileged_command_prefix(sys.executable))]
        return unitdir, test_env, exec_flags
    unitdir = GO_DIR / "covdata-unit"
    if unitdir.exists():
        shutil.rmtree(unitdir)
    unitdir.mkdir()
    return unitdir, test_env, []


def _run_go_unit_tests(
    unitdir: Path, test_env: dict[str, str], exec_flags: list[str]
) -> bool:
    jflags = json_flags(test_env)
    with phase("go test -cover"):
        test_proc = run(
            [
                "go",
                "test",
                "-count=1",
                "-cover",
                *jflags,
                *exec_flags,
                "./...",
                "-args",
                f"-test.gocoverdir={unitdir}",
            ],
            cwd=GO_DIR,
            env=test_env,
            check=False,
        )
    cases = go_cases(test_proc.stdout) if jflags else []
    write_report(test_env, "go", cases)
    unit_ok = test_proc.returncode == 0
    if jflags and sys.platform != "win32":
        disallowed = disallowed_go_skips(cases, suite="full")
        if disallowed:
            unit_ok = False
            names = ", ".join(case.name for case in disallowed)
            warn(f"[coverage] go: disallowed POSIX skips: {names}")
    if not unit_ok:
        warn("[coverage] go: go test FAILED:")
        warn(go_output_text(test_proc.stdout or "")[-2000:])
    return unit_ok


def cov_go() -> Result | None:
    if not have("go") or not (GO_DIR / "go.mod").exists():
        return None
    say("[coverage] go: build -cover + run conformance + go test -cover ...")
    suffix = ".exe" if sys.platform == "win32" else ""
    binary = GO_DIR / f"walker-cov{suffix}"
    with phase("go build -cover"):
        run(["go", "build", "-cover", "-o", str(binary), "."], cwd=GO_DIR)
    covdir = GO_DIR / "covdata"
    if covdir.exists():
        shutil.rmtree(covdir)
    covdir.mkdir()
    env = dict(os.environ, GOCOVERDIR=str(covdir), WALKER_BIN_GO=str(binary))
    ok, passed, failed = run_conformance("go", env)
    # Also run native unit tests, writing their coverage into a sibling dir
    # in covdata (binary) format so we can merge with the integration data.
    use_unpriv = should_drop_privileges()
    with unprivileged_exec_context() if use_unpriv else nullcontext(None) as unpriv:
        unitdir, test_env, exec_flags = _prepare_unit_covdir(unpriv, env)
        unit_ok = _run_go_unit_tests(unitdir, test_env, exec_flags)
        if not unit_ok:
            ok = False
            failed += 1
        else:
            passed += 1
        # Merge integration + unit coverage by passing both dirs to textfmt.
        txt = GO_DIR / "go-cov.txt"
        merged_input = f"{covdir},{unitdir}" if any(unitdir.iterdir()) else str(covdir)
        try:
            with phase("covdata textfmt"):
                run(
                    [
                        "go",
                        "tool",
                        "covdata",
                        "textfmt",
                        f"-i={merged_input}",
                        f"-o={txt}",
                    ],
                    cwd=GO_DIR,
                )
        except subprocess.CalledProcessError as exc:
            warn(f"[coverage] go: export failed: {exc}")
            return Result(
                "go",
                "statements",
                0,
                0,
                conformance_ok=ok,
                conformance_passed=passed,
                conformance_failed=failed,
                note=f"export error: {exc}",
                conformance_ran=True,
                unit_ran=True,
                unit_ok=unit_ok,
            )
    covered, total, per_file = _go_counts(txt)
    files = sorted((Path(f).name, c, t) for f, (c, t) in per_file.items())
    return Result(
        "go",
        "statements",
        covered,
        total,
        files,
        ok,
        passed,
        failed,
        conformance_ran=True,
        unit_ran=True,
        unit_ok=unit_ok,
    )


def _go_counts(txt_path: Path) -> tuple[int, int, dict[str, tuple[int, int]]]:
    total = covered = 0
    per_file: dict[str, list[int]] = {}
    for line in txt_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("mode:"):
            continue
        # "walker/main.go:120.13,134.2 4 1"  ->  loc  numstmt  count
        loc, numstmt, count = line.rsplit(" ", 2)
        fname = loc.split(":", 1)[0]
        statements, hits = int(numstmt), int(count)
        total += statements
        slot = per_file.setdefault(fname, [0, 0])
        slot[1] += statements
        if hits > 0:
            covered += statements
            slot[0] += statements
    return covered, total, {f: (c, t) for f, (c, t) in per_file.items()}
