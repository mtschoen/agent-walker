"""C++ collector: clang source-based coverage."""

from __future__ import annotations

from contextlib import nullcontext
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from coverage_common import (
    CPP_DIR,
    UNPRIV_STAGE_DIR_ENV,
    Result,
    have,
    run,
    run_conformance,
    should_drop_privileges,
    unprivileged_command_prefix,
    unprivileged_exec_context,
)
from coverage_llvm import accumulate_region_lines, summarize_lines
from coverage_schedule import phase, say, warn
from native_junit import cpp_cases, summarize_cases, write_report

_FETCHCONTENT_SOURCE_VARIABLES = (
    ("WALKER_ZSTD_SOURCE_DIR", "FETCHCONTENT_SOURCE_DIR_ZSTD"),
    ("WALKER_SIMDJSON_SOURCE_DIR", "FETCHCONTENT_SOURCE_DIR_SIMDJSON"),
)


def fetchcontent_source_arguments(environ: dict[str, str]) -> list[str]:
    """CMake flags that point FetchContent at pre-provisioned source trees.

    ci/baked-toolchain.sh exports WALKER_ZSTD_SOURCE_DIR and
    WALKER_SIMDJSON_SOURCE_DIR on a fleet runner whose image bakes the pinned
    trees; with them set CMake never contacts github.com. Unset (a developer's
    machine) FetchContent downloads as before, and an empty override clears any
    provisioned path cached by an earlier configure; the CI workflow, not this
    function, fails a runner that lacks the trees.
    """
    return [
        f"-D{cmake_variable}={environ.get(variable, '')}"
        for variable, cmake_variable in _FETCHCONTENT_SOURCE_VARIABLES
    ]


def vendored_source_pattern(environ: dict[str, str]) -> str:
    """Regex alternation matching every vendored C++ source path.

    A downloaded dependency lives under build/_deps. A pre-provisioned tree
    (WALKER_*_SOURCE_DIR) is compiled from where the runner image put it, so
    without its own entry its lines would join the coverage denominator.
    """
    patterns = ["_deps/"]
    for variable, _cmake_variable in _FETCHCONTENT_SOURCE_VARIABLES:
        directory = environ.get(variable, "").rstrip("/")
        if directory:
            patterns.append(re.escape(directory + "/"))
    return "|".join(patterns)


WINDOWS_UNSUPPORTED_NOTE = (
    "not supported on Windows: the Visual Studio generator builds with MSVC, "
    "which ignores the clang coverage flags; measure C++ coverage on Linux"
)


def _export_cpp_coverage(
    build: Path, profraw_dir: Path, binary: Path, test_binary: Path
) -> tuple[int, int, list[tuple[str, int, int]]]:
    profdata = build / "cpp.profdata"
    raws = [str(p) for p in profraw_dir.glob("*.profraw")]
    per_file_lines: dict[str, dict[int, bool]] = {}
    vendored = vendored_source_pattern(os.environ)
    with phase("llvm-profdata merge"):
        run(["llvm-profdata", "merge", "-sparse", *raws, "-o", str(profdata)])
    # Export each binary separately and union per line. The two binaries
    # compile the same production sources (the test TU #includes them), and
    # llvm-cov's multi-object report counts each binary's copy of a function
    # as its own instantiation: a line missed in just one copy reports as
    # missed even when the other copy ran it.
    for obj in (binary, test_binary):
        with phase(f"llvm-cov export {obj.name}"):
            export_json = run(
                [
                    "llvm-cov",
                    "export",
                    str(obj),
                    f"-instr-profile={profdata}",
                    f"-ignore-filename-regex={vendored}|tests/",
                ]
            ).stdout
            accumulate_region_lines(
                export_json, per_file_lines, exclude=rf"{vendored}|/tests/"
            )
    return summarize_lines(per_file_lines)


def _configure_and_build_cpp(build: Path) -> tuple[Path, Path]:
    cfg_env = dict(os.environ, CC="clang", CXX="clang++")
    cmake_args = [
        "cmake",
        "-S",
        str(CPP_DIR),
        "-B",
        str(build),
        "-DCMAKE_BUILD_TYPE=Debug",
        "-DWALKER_COVERAGE=ON",
        "-DWALKER_BUILD_TESTS=ON",
        *fetchcontent_source_arguments(os.environ),
    ]
    fetched = CPP_DIR / "build" / "_deps"
    if fetched.is_dir():
        cmake_args.append(f"-DFETCHCONTENT_BASE_DIR={fetched}")
    with phase("cmake configure"):
        run(cmake_args, env=cfg_env)
    with phase("cmake build"):
        run(["cmake", "--build", str(build), "-j"], env=cfg_env)
    return build / "walker", build / "walker_unit_tests"


def _run_cpp_unit_tests(
    test_binary: Path, env: dict[str, str], profraw_dir: Path
) -> bool:
    with (
        unprivileged_exec_context() if should_drop_privileges() else nullcontext(None)
    ) as unpriv:
        test_env = dict(env)
        test_cmd = [str(test_binary)]
        unit_profraw: Path | None = None
        if unpriv is not None:
            stage_dir, uid, gid = unpriv
            unit_profraw = stage_dir / "profraw"
            unit_profraw.mkdir(mode=0o700)
            os.chmod(unit_profraw, 0o700)
            os.chown(unit_profraw, uid, gid)
            test_env[UNPRIV_STAGE_DIR_ENV] = str(stage_dir)
            test_env["LLVM_PROFILE_FILE"] = str(unit_profraw / "cpp-unit-%p.profraw")
            test_cmd = [
                *unprivileged_command_prefix(sys.executable),
                str(test_binary),
            ]
        with phase("unit tests"):
            test_proc = run(test_cmd, env=test_env, check=False)
        if unit_profraw is not None:
            for raw in unit_profraw.glob("*.profraw"):
                shutil.copy2(raw, profraw_dir / raw.name)
    cases = cpp_cases(test_proc.stderr)
    write_report(env, "cpp", cases)
    unit_ok = test_proc.returncode == 0
    summary = summarize_cases(cases)
    if sys.platform != "win32" and summary.skipped > 0:
        unit_ok = False
        names = ", ".join(name for name, _reason in summary.skipped_cases)
        warn(f"[coverage] cpp: disallowed POSIX skips: {names}")
    if not unit_ok:
        warn("[coverage] cpp: walker_unit_tests FAILED:")
        warn((test_proc.stderr or "")[-2000:])
    return unit_ok


def cov_cpp() -> Result | None:
    # Checked before configuring: a Visual Studio build succeeds with
    # uninstrumented binaries in a per-configuration subdirectory, so going
    # further only fails later for a reason unrelated to the code under test.
    if sys.platform == "win32":
        return Result(
            "cpp",
            "lines",
            0,
            0,
            note=WINDOWS_UNSUPPORTED_NOTE,
            conformance_ran=False,
            unit_ran=False,
        )
    if not (
        have("clang++") and have("llvm-profdata") and have("llvm-cov") and have("cmake")
    ):
        return Result(
            "cpp",
            "lines",
            0,
            0,
            note="need clang++, cmake, llvm-profdata, llvm-cov",
            conformance_ran=False,
            unit_ran=False,
        )
    say("[coverage] cpp: configure WALKER_COVERAGE build + run conformance ...")
    build = CPP_DIR / "build-cov"
    profraw_dir = build / "profraw"
    profraw_dir.mkdir(parents=True, exist_ok=True)
    for stale in profraw_dir.glob("*.profraw"):
        stale.unlink()
    binary, test_binary = _configure_and_build_cpp(build)
    env = dict(
        os.environ,
        LLVM_PROFILE_FILE=str(profraw_dir / "cpp-%p.profraw"),
        WALKER_BIN_CPP=str(binary),
    )
    ok, passed, failed = run_conformance("cpp", env)
    unit_ok = _run_cpp_unit_tests(test_binary, env, profraw_dir)
    if not unit_ok:
        ok = False
        failed += 1
    else:
        passed += 1
    try:
        covered, total, files = _export_cpp_coverage(
            build, profraw_dir, binary, test_binary
        )
    except subprocess.CalledProcessError as exc:
        warn(f"[coverage] cpp: export failed: {exc}")
        return Result(
            "cpp",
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
    return Result(
        "cpp",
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
