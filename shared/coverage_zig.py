"""Zig collector: LLVM-backend build run under kcov."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from coverage_common import COVERAGE_DIR, ZIG_DIR, Result, have, run, run_conformance
from coverage_schedule import phase, say, warn


def find_kcov() -> str | None:
    """Locate a DWARF5-capable kcov.

    Stock kcov releases (and the liyu1981/zig-kcov fork) cannot parse the DWARF
    that modern Zig/Clang emit — they crash or silently report zero lines. The
    upstream master build does work, so we look for it explicitly first.
    Override with the KCOV env var.
    """
    explicit = os.environ.get("KCOV")
    if explicit and Path(explicit).is_file():
        return explicit
    candidates = [
        Path.home() / ".local/src/kcov-master/build/src/kcov",
        Path.home() / ".local/bin/kcov-master",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which("kcov")


def _merge_kcov_runs(
    kcov: str,
    kcov_out: Path,
    runs_dir: Path,
    test_outcome: tuple[bool, int, int, bool],
) -> Result:
    ok, passed, failed, unit_ok = test_outcome
    run_dirs = sorted(str(p) for p in runs_dir.iterdir() if p.is_dir())
    try:
        if run_dirs:
            with phase(f"kcov merge ({len(run_dirs)} runs)"):
                run([kcov, "--merge", str(kcov_out), *run_dirs])
    except subprocess.CalledProcessError as exc:
        warn(f"[coverage] zig: export failed: {exc}")
        return Result(
            "zig",
            "lines",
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
    cov_json = _find_kcov_json(kcov_out)
    if not cov_json:
        return Result(
            "zig",
            "lines",
            0,
            0,
            conformance_ok=ok,
            conformance_passed=passed,
            conformance_failed=failed,
            note="kcov produced no coverage.json",
            conformance_ran=True,
            unit_ran=True,
            unit_ok=unit_ok,
        )
    data = json.loads(cov_json.read_text())
    covered = int(data["covered_lines"])
    total = int(data["total_lines"])
    files = sorted(
        (Path(f["file"]).name, int(f["covered_lines"]), int(f["total_lines"]))
        for f in data["files"]
    )
    return Result(
        "zig",
        "lines",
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


def cov_zig() -> Result | None:
    if sys.platform == "win32":
        return Result(
            "zig",
            "lines",
            0,
            0,
            note="kcov is not supported on Windows",
            conformance_ran=False,
            unit_ran=False,
        )
    if not have("zig") or not (ZIG_DIR / "build.zig").exists():
        return None
    kcov = find_kcov()
    if not kcov:
        return Result(
            "zig",
            "lines",
            0,
            0,
            note="no DWARF5-capable kcov found (build SimonKagstrom/kcov master; set $KCOV)",
            conformance_ran=False,
            unit_ran=False,
        )
    say("[coverage] zig: LLVM-backend build + run conformance under kcov ...")
    for stale in (ZIG_DIR / ".zig-cache", ZIG_DIR / "zig-out"):
        if stale.exists():
            shutil.rmtree(stale)
    with phase("zig build"):
        run(["zig", "build", "-Dcoverage=true", "-Doptimize=Debug"], cwd=ZIG_DIR)
    real_bin = ZIG_DIR / "zig-out" / "bin" / "walker"
    kcov_out = COVERAGE_DIR / "zig"
    runs_dir = COVERAGE_DIR / "zig-runs"
    for stale_dir in (kcov_out, runs_dir):
        if stale_dir.exists():
            shutil.rmtree(stale_dir)
    kcov_out.mkdir(parents=True)
    runs_dir.mkdir(parents=True)
    wrapper = COVERAGE_DIR / "walker-kcov.sh"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'd=$(mktemp -d "{runs_dir}/run-XXXXXXXX")\n'
        f'exec "{kcov}" --collect-only --include-path="{ZIG_DIR / "src"}" "$d" "{real_bin}" "$@"\n'
    )
    wrapper.chmod(0o755)
    env = dict(os.environ, WALKER_BIN_ZIG=str(wrapper))
    ok, passed, failed = run_conformance("zig", env)
    unit_test_bin = COVERAGE_DIR / "zig-unit-tests"
    with phase("zig unit tests"):
        run(
            ["zig", "test", "src/main.zig", "-fllvm", f"-femit-bin={unit_test_bin}"],
            cwd=ZIG_DIR,
        )
        unit_proc = run(
            [
                kcov,
                "--collect-only",
                f"--include-path={ZIG_DIR / 'src'}",
                str(runs_dir / "unit-tests"),
                str(unit_test_bin),
            ],
            cwd=ZIG_DIR,
            check=False,
        )
    unit_ok = unit_proc.returncode == 0
    if not unit_ok:
        ok = False
        failed += 1
        warn("[coverage] zig: unit tests FAILED:")
        warn((unit_proc.stderr or unit_proc.stdout or "")[-2000:])
    else:
        passed += 1
    return _merge_kcov_runs(kcov, kcov_out, runs_dir, (ok, passed, failed, unit_ok))


def _find_kcov_json(outdir: Path) -> Path | None:
    candidates = [p for p in outdir.rglob("coverage.json")]
    # Prefer a merged report with actual files over an empty per-run stub.
    best = None
    for path in candidates:
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        if int(data.get("total_lines", 0)) > 0:
            if best is None or int(data["total_lines"]) >= int(
                json.loads(best.read_text())["total_lines"]
            ):
                best = path
    return best
