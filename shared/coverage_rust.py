"""Rust collector: cargo-llvm-cov external-test workflow."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from coverage_common import RUST_DIR, Result, have, run, run_conformance
from coverage_llvm import llvm_lines_excluding_tests
from coverage_schedule import phase, say, warn
from native_junit import rust_cases, write_report


def _rust_test_module_starts() -> dict[str, int]:
    """Map of source file path -> first line of its `#[cfg(test)] mod tests {`
    block, or sys.maxsize when the file has no inline tests; integration test
    files under rust/tests map to 0. Used to exclude test lines from the Rust
    coverage denominator, since cargo test's instrumentation otherwise counts
    test fns alongside production code.
    """
    starts: dict[str, int] = {}
    for src in (RUST_DIR / "src").rglob("*.rs"):
        first = sys.maxsize
        with src.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                stripped = line.strip()
                if stripped.startswith("#[cfg(test)]"):
                    first = lineno
                    break
        starts[str(src)] = first
    for integration_test in (RUST_DIR / "tests").rglob("*.rs"):
        starts[str(integration_test)] = 0
    return starts


def _rust_env() -> dict:
    env = dict(os.environ)
    out = run([_CARGO, "llvm-cov", "show-env", "--sh"], cwd=RUST_DIR).stdout
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("export ") or "=" not in line:
            continue
        key, value = line[len("export ") :].split("=", 1)
        env[key.strip()] = value.strip().strip("'\"")
    # The release profile strips symbols and uses fat LTO; both corrupt coverage
    # mapping. Override via env so we never have to touch Cargo.toml.
    env["CARGO_PROFILE_RELEASE_STRIP"] = "false"
    env["CARGO_PROFILE_RELEASE_LTO"] = "false"
    return env


_CARGO = "cargo"


def cov_rust() -> Result | None:
    if not have(_CARGO) or not (RUST_DIR / "Cargo.toml").exists():
        return None
    if run([_CARGO, "llvm-cov", "--version"], check=False).returncode != 0:
        return Result(
            "rust",
            "lines",
            0,
            0,
            note="cargo-llvm-cov not installed (cargo install cargo-llvm-cov)",
            conformance_ran=False,
            unit_ran=False,
        )
    say("[coverage] rust: build instrumented + run conformance + cargo test ...")
    with phase("show-env"):
        env = _rust_env()
    with phase("clean"):
        run([_CARGO, "llvm-cov", "clean", "--workspace"], cwd=RUST_DIR, env=env)
    with phase("build instrumented"):
        # --all-targets also builds the unit-test harness in parallel, so the
        # later `cargo test` finds everything fresh and only runs.
        run(
            [_CARGO, "build", "--release", "--locked", "--all-targets"],
            cwd=RUST_DIR,
            env=env,
        )
    if env.get("CARGO_TARGET_DIR") and not env.get("WALKER_BIN_RUST"):
        exe = ".exe" if sys.platform == "win32" else ""
        candidate = Path(env["CARGO_TARGET_DIR"]) / "release" / f"walker{exe}"
        if candidate.is_file():
            env["WALKER_BIN_RUST"] = str(candidate)
    ok, passed, failed = run_conformance("rust", env)
    # Also exercise #[cfg(test)] modules. `cargo test --release` produces
    # profraw files under the same LLVM_PROFILE_FILE pattern as the build,
    # so the unit-test runs merge into the same coverage report. A failing
    # unit test MUST fail the gate (a silent check=False here once masked
    # two broken tests).
    with phase("cargo test"):
        test_proc = run(
            [_CARGO, "test", "--release", "--locked", "--no-fail-fast"],
            cwd=RUST_DIR,
            env=env,
            check=False,
        )
    write_report(env, "rust", rust_cases(test_proc.stdout, test_proc.stderr))
    unit_ok = test_proc.returncode == 0
    if not unit_ok:
        ok = False
        failed += 1
        warn("[coverage] rust: cargo test FAILED:")
        warn((test_proc.stdout or "")[-2000:])
    else:
        passed += 1
    # Use the full export (with function/region detail) so we can filter out
    # inline #[cfg(test)] mod tests blocks from the denominator. Otherwise the
    # cargo-test binary's instrumentation inflates both covered and total with
    # test-only code, distorting the metric.
    try:
        with phase("llvm-cov report"):
            export_json = run(
                [_CARGO, "llvm-cov", "report", "--release", "--json"],
                cwd=RUST_DIR,
                env=env,
            ).stdout
    except subprocess.CalledProcessError as exc:
        warn(f"[coverage] rust: export failed: {exc}")
        return Result(
            "rust",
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
    test_starts = _rust_test_module_starts()
    covered, total, files = llvm_lines_excluding_tests(export_json, test_starts)
    return Result(
        "rust",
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
