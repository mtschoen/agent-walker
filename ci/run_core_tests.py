#!/usr/bin/env python3
"""Platform-agnostic, instrument-free CI entry point for agent-walker."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import os
import re
import shlex
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
SHARED_DIR = ROOT / "shared"
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))

from coverage import (  # noqa: E402
    _parse_baseline,
    collect_results,
    evaluate_gate,
    normalize_results,
    print_gate_outcome,
    print_summary_table,
    write_report as write_coverage_report,
)
from coverage_common import (  # noqa: E402
    DEFAULT_RUN_TIMEOUT_SECONDS,
    JUNIT_DIRECTORY_ENV,
    UNPRIV_STAGE_DIR_ENV,
    Result,
    should_drop_privileges,
    unprivileged_command_prefix,
    unprivileged_exec_context,
)
from coverage_cpp import fetchcontent_source_arguments  # noqa: E402
from native_junit import (  # noqa: E402
    cpp_cases,
    disallowed_go_skips,
    go_cases,
    go_output_text,
    rust_cases,
    summarize_cases,
    write_report,
)
from process_safe import ProcessResult, ProcessTimeout, run_captured  # noqa: E402

LANGUAGES = ("rust", "cpp", "go", "zig")
SUITES = ("core", "os-specific", "full")
BUILD_ENV_KEYS = frozenset({"CARGO_TARGET_DIR", "ZIG_LOCAL_CACHE_DIR"})

Runner = Callable[..., ProcessResult]
Collector = Callable[[Sequence[str]], Sequence[Optional[Result]]]


@dataclass(frozen=True)
class Selection:
    languages: tuple[str, ...]
    any_selected: bool


@dataclass(frozen=True)
class RunContext:
    suite: str
    junit_dir: Path | None
    repo_root: Path
    env: dict[str, str]
    is_windows: bool
    runner: Runner = run_captured
    python_executable: str = sys.executable
    collector: Collector | None = None


def parse_bool_value(raw: str, name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in ("true", "false"):
        return normalized == "true"
    raise ValueError(f"{name} must be 'true' or 'false', got {raw!r}")


def resolve_selection(
    flag_values: Mapping[str, str | None],
    any_flag: str | None,
    environ: Mapping[str, str],
) -> Selection:
    selected = tuple(
        lang
        for lang in LANGUAGES
        if parse_bool_value(
            flag_values.get(lang)
            if flag_values.get(lang) is not None
            else environ.get(f"RUN_{lang.upper()}", "false"),
            f"--{lang}/RUN_{lang.upper()}",
        )
    )
    raw_any = any_flag if any_flag is not None else environ.get("RUN_ANY", "false")
    any_selected = parse_bool_value(raw_any, "--any/RUN_ANY")
    if any_selected and not selected:
        raise ValueError(
            "inconsistent selection: any=true with zero languages selected"
        )
    if not any_selected and selected:
        raise ValueError(
            f"inconsistent selection: any=false with languages selected ({', '.join(selected)})"
        )
    return Selection(languages=selected, any_selected=any_selected)


def normalize_runtime_env(
    environ: Mapping[str, str], *, junit_dir: Path | None, is_windows: bool
) -> dict[str, str]:
    env = dict(environ)
    for key in ("TMPDIR", "TEMP", "TMP") if is_windows else ("TMPDIR",):
        if env.get(key):
            env[key] = os.path.realpath(env[key])
    if junit_dir is not None:
        junit_dir.mkdir(parents=True, exist_ok=True)
        env[JUNIT_DIRECTORY_ENV] = str(junit_dir)
    else:
        env.pop(JUNIT_DIRECTORY_ENV, None)
    return env


def _invoke(
    runner: Runner, command: list[str], *, cwd: Path, env: dict[str, str]
) -> ProcessResult:
    try:
        return runner(
            command,
            cwd=str(cwd),
            env=env,
            check=False,
            timeout=DEFAULT_RUN_TIMEOUT_SECONDS,
            encoding="utf-8",
            errors="replace",
        )
    except ProcessTimeout as error:
        return ProcessResult(
            124,
            error.stdout,
            f"{error.stderr}\ncommand timed out after {error.timeout:g}s: {command}\n",
        )
    except OSError as error:
        return ProcessResult(127, "", f"failed to launch {command}: {error}\n")


def _write_output(stdout: str, stderr: str) -> None:
    for stream, output in ((sys.stdout, stdout), (sys.stderr, stderr)):
        if output:
            stream.write(output if output.endswith("\n") else f"{output}\n")


def _emit_output(label: str, stdout: str, stderr: str) -> None:
    print(f"::error::{label}", file=sys.stderr)
    _write_output(stdout, stderr)


def _load_build_env_file(env_file: Path, env: dict[str, str]) -> None:
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if sep and key in BUILD_ENV_KEYS and value:
            env[key] = value


def _posix_build_commands(
    lang: str, root: Path, env: Mapping[str, str]
) -> list[tuple[list[str], Path]]:
    if lang == "cpp":
        configure = ["cmake", "-S", "cpp", "-B", "cpp/build"]
        configure += [
            "-DCMAKE_BUILD_TYPE=Release",
            "-DWALKER_BUILD_TESTS=ON",
            *fetchcontent_source_arguments(dict(env)),
        ]
        return [
            (configure, root),
            (["cmake", "--build", "cpp/build", "--config", "Release", "-j"], root),
        ]
    commands = {
        "rust": ["cargo", "build", "--release", "--locked", "--all-targets"],
        "go": ["go", "build", "-o", "walker", "."],
        "zig": ["zig", "build"],
    }
    return [(commands[lang], root / lang)]


def build_selected(languages: Sequence[str], ctx: RunContext) -> bool:
    if ctx.is_windows:
        with tempfile.TemporaryDirectory(prefix="walker-build-env-") as temp_dir:
            env_file = Path(temp_dir) / "build.env"
            build_env = ctx.env | {
                f"RUN_{lang.upper()}": str(lang in languages).lower()
                for lang in LANGUAGES
            }
            build_env["WALKER_BUILD_ENV_FILE"] = str(env_file)
            script = ctx.repo_root / "ci" / "build-windows.ps1"
            proc = _invoke(
                ctx.runner,
                ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(script)],
                cwd=ctx.repo_root,
                env=build_env,
            )
            if not _check_proc("Windows build", proc):
                return False
            _load_build_env_file(env_file, ctx.env)
        return True

    for lang in languages:
        for command, cwd in _posix_build_commands(lang, ctx.repo_root, ctx.env):
            proc = _invoke(ctx.runner, command, cwd=cwd, env=ctx.env)
            if proc.returncode != 0:
                _emit_output(
                    f"{lang} build failed (exit {proc.returncode}): {' '.join(command)}",
                    proc.stdout,
                    proc.stderr,
                )
                return False
    return True


def _is_executable(path: Path, *, is_windows: bool) -> bool:
    return path.is_file() and (is_windows or os.access(path, os.X_OK))


def _cpp_candidates(root: Path, stem: str, is_windows: bool) -> list[Path]:
    suffix = ".exe" if is_windows else ""
    build = root / "cpp" / "build"
    paths = [build / "Release" / f"{stem}{suffix}", build / f"{stem}{suffix}"]
    return paths if is_windows else list(reversed(paths))


def binary_candidates(lang: str, ctx: RunContext) -> list[Path]:
    override = ctx.env.get(f"WALKER_BIN_{lang.upper()}")
    if override:
        return [Path(override)]
    root, suffix = ctx.repo_root, ".exe" if ctx.is_windows else ""
    return {
        "rust": [root / "rust" / "target" / "release" / f"walker{suffix}"],
        "cpp": _cpp_candidates(root, "walker", ctx.is_windows),
        "go": [root / "go" / f"walker{suffix}"],
        "zig": [root / "zig" / "zig-out" / "bin" / f"walker{suffix}"],
    }[lang]


def resolve_binaries(
    languages: Sequence[str], ctx: RunContext
) -> tuple[dict[str, Path], Path | None, list[str]]:
    binaries: dict[str, Path] = {}
    errors: list[str] = []

    def pick(label: str, candidates: list[Path]) -> Path | None:
        found = next(
            (p for p in candidates if _is_executable(p, is_windows=ctx.is_windows)),
            None,
        )
        if found is None:
            errors.append(
                f"missing executable for {label} (checked: {', '.join(map(str, candidates))})"
            )
        return found

    for lang in languages:
        found = pick(lang, binary_candidates(lang, ctx))
        if found is not None:
            binaries[lang] = found
    cpp_test = (
        pick(
            "cpp unit tests",
            _cpp_candidates(ctx.repo_root, "walker_unit_tests", ctx.is_windows),
        )
        if "cpp" in languages
        else None
    )
    return binaries, cpp_test, errors


def _check_proc(label: str, proc: ProcessResult, stdout: str | None = None) -> bool:
    if proc.returncode:
        print(f"::error::{label} failed (exit {proc.returncode})", file=sys.stderr)
    _write_output(proc.stdout if stdout is None else stdout, proc.stderr)
    return proc.returncode == 0


def _run_pytest_suite(ctx: RunContext) -> bool:
    command = [ctx.python_executable, "-m", "pytest", "--strict-markers"]
    if ctx.suite == "core":
        command.extend(["-m", "not os_specific"])
    elif ctx.suite == "os-specific":
        command.extend(["-m", "os_specific"])
    if ctx.junit_dir is not None:
        command.append(f"--junitxml={ctx.junit_dir / f'pytest-{ctx.suite}.junit.xml'}")
    command.extend(["-q", "ci", "search"])
    return _check_proc(
        f"pytest ({ctx.suite})",
        _invoke(ctx.runner, command, cwd=ctx.repo_root, env=ctx.env),
    )


def _run_rust_unit(ctx: RunContext, _cpp_test: Path | None) -> bool:
    cmd = ["cargo", "test", "--release", "--locked", "--no-fail-fast"]
    if ctx.suite == "core":
        cmd.extend(["--", "--skip", "os_specific_"])
    elif ctx.suite == "os-specific":
        cmd.append("os_specific_")
    proc = _invoke(ctx.runner, cmd, cwd=ctx.repo_root / "rust", env=ctx.env)
    if ctx.junit_dir is not None:
        write_report(ctx.env, "rust", rust_cases(proc.stdout, proc.stderr))
    return _check_proc("rust unit tests", proc)


def _run_go_unit(ctx: RunContext, _cpp_test: Path | None) -> bool:
    cmd = ["go", "test", "-count=1", "-json"]
    if ctx.suite == "core":
        cmd.extend(["-skip", "^TestOSSpecific"])
    elif ctx.suite == "os-specific":
        cmd.extend(["-run", "^TestOSSpecific"])
    env = dict(ctx.env)
    use_unpriv = not ctx.is_windows and should_drop_privileges(
        is_windows=ctx.is_windows
    )
    with unprivileged_exec_context() if use_unpriv else nullcontext(None) as unpriv:
        if unpriv is not None:
            stage_dir, _uid, _gid = unpriv
            env[UNPRIV_STAGE_DIR_ENV] = str(stage_dir)
            cmd.extend(
                [
                    "-exec",
                    shlex.join(unprivileged_command_prefix(ctx.python_executable)),
                ]
            )
        cmd.append("./...")
        proc = _invoke(ctx.runner, cmd, cwd=ctx.repo_root / "go", env=env)
    cases = go_cases(proc.stdout)
    if ctx.junit_dir is not None:
        write_report(ctx.env, "go", cases)
    summary = summarize_cases(cases)
    print(summary.format_line("unit:go"))
    ok = _check_proc("go unit tests", proc, stdout=go_output_text(proc.stdout))
    if not ctx.is_windows:
        disallowed = disallowed_go_skips(cases, suite=ctx.suite)
        if disallowed:
            names = ", ".join(case.name for case in disallowed)
            print(
                f"::error::go unit tests ({ctx.suite}) skipped on POSIX: {names}",
                file=sys.stderr,
            )
            ok = False
    return ok


def _run_cpp_unit(ctx: RunContext, cpp_test: Path | None) -> bool:
    assert cpp_test is not None
    suite_args = [f"--{ctx.suite}"] if ctx.suite != "full" else []
    env = dict(ctx.env)
    use_unpriv = not ctx.is_windows and should_drop_privileges(
        is_windows=ctx.is_windows
    )
    with unprivileged_exec_context() if use_unpriv else nullcontext(None) as unpriv:
        if unpriv is not None:
            stage_dir, _uid, _gid = unpriv
            env[UNPRIV_STAGE_DIR_ENV] = str(stage_dir)
            cmd = [
                *unprivileged_command_prefix(ctx.python_executable),
                str(cpp_test),
                *suite_args,
            ]
        else:
            cmd = [str(cpp_test), *suite_args]
        proc = _invoke(ctx.runner, cmd, cwd=ctx.repo_root, env=env)
    cases = cpp_cases(proc.stderr)
    if ctx.junit_dir is not None:
        write_report(ctx.env, "cpp", cases)
    summary = summarize_cases(cases)
    print(summary.format_line("unit:cpp"))
    ok = _check_proc("cpp unit tests", proc)
    if (
        not ctx.is_windows
        and ctx.suite in ("os-specific", "full")
        and summary.skipped > 0
    ):
        names = ", ".join(name for name, _reason in summary.skipped_cases)
        print(
            f"::error::cpp unit tests ({ctx.suite}) skipped on POSIX: {names}",
            file=sys.stderr,
        )
        ok = False
    return ok


def _run_zig_unit(ctx: RunContext, _cpp_test: Path | None) -> bool:
    cmd = ["zig", "test", "src/main.zig"]
    if ctx.suite == "core":
        cmd.extend(["--test-filter", "core:"])
    elif ctx.suite == "os-specific":
        cmd.extend(["--test-filter", "os_specific:"])
    return _check_proc(
        "zig unit tests",
        _invoke(ctx.runner, cmd, cwd=ctx.repo_root / "zig", env=ctx.env),
    )


_UNIT_RUNNERS: dict[str, Callable[[RunContext, Path | None], bool]] = {
    "rust": _run_rust_unit,
    "go": _run_go_unit,
    "cpp": _run_cpp_unit,
    "zig": _run_zig_unit,
}


def _run_conformance(lang: str, binary: Path, ctx: RunContext) -> bool:
    lang_env = {**ctx.env, f"WALKER_BIN_{lang.upper()}": str(binary)}
    cmd = [
        ctx.python_executable,
        str(ctx.repo_root / "shared" / "conformance.py"),
        lang,
    ]
    if ctx.suite == "core":
        cmd += ["--suite", "portable"]
    elif ctx.suite == "os-specific":
        cmd += ["--suite", "platform"]
    if ctx.junit_dir is not None:
        cmd += ["--junit-xml", str(ctx.junit_dir / f"conformance-{lang}.junit.xml")]
    proc = _invoke(ctx.runner, cmd, cwd=ctx.repo_root, env=lang_env)
    skip_re = rf"^\s*\[\s*{re.escape(lang)}\]\s+SKIP\b"
    skipped = re.search(skip_re, proc.stdout + proc.stderr, re.MULTILINE) is not None
    if skipped:
        _emit_output(
            f"conformance ({lang}) reported SKIP for selected binary",
            proc.stdout,
            proc.stderr,
        )
        return False
    return _check_proc(f"conformance ({lang})", proc)


def run_core(selection: Selection, ctx: RunContext) -> int:
    if not selection.any_selected:
        print("No implementations selected; skipping core tests.")
        return 0
    if not build_selected(selection.languages, ctx):
        return 1
    binaries, cpp_test_binary, missing = resolve_binaries(selection.languages, ctx)
    if missing:
        for message in missing:
            print(f"::error::{message}", file=sys.stderr)
        return 1

    failures: list[str] = []
    if not _run_pytest_suite(ctx):
        failures.append("pytest")
    for lang in selection.languages:
        if not _UNIT_RUNNERS[lang](ctx, cpp_test_binary):
            failures.append(f"unit:{lang}")
    for lang in selection.languages:
        if not _run_conformance(lang, binaries[lang], ctx):
            failures.append(f"conformance:{lang}")
    if failures:
        print(f"::error::Failed suites: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


def _suite_ran(result: Result, flag: bool | None) -> bool:
    return flag if flag is not None else result.total > 0


def _run_fallback_suites(
    fallback_langs: Sequence[str],
    need_unit: Mapping[str, bool],
    need_conf: Mapping[str, bool],
    ctx: RunContext,
) -> list[str]:
    if not fallback_langs:
        return []
    if not build_selected(fallback_langs, ctx):
        return [f"fallback-build:{','.join(fallback_langs)}"]
    binaries, cpp_test_binary, missing = resolve_binaries(fallback_langs, ctx)
    if missing:
        for message in missing:
            print(f"::error::{message}", file=sys.stderr)
        return ["fallback-binaries"]
    failures: list[str] = []
    for lang in fallback_langs:
        if need_unit[lang] and not _UNIT_RUNNERS[lang](ctx, cpp_test_binary):
            failures.append(f"unit:{lang}")
    for lang in fallback_langs:
        if need_conf[lang] and not _run_conformance(lang, binaries[lang], ctx):
            failures.append(f"conformance:{lang}")
    return failures


def run_full_with_coverage(
    selection: Selection,
    ctx: RunContext,
    *,
    baseline: Mapping[str, float],
    baseline_mode: bool,
) -> int:
    if not selection.any_selected:
        print("No implementations selected; skipping full coverage tests.")
        return 0

    test_failures: list[str] = []
    if not _run_pytest_suite(ctx):
        test_failures.append("pytest")

    previous_junit_env = os.environ.get(JUNIT_DIRECTORY_ENV)
    if ctx.junit_dir is not None:
        os.environ[JUNIT_DIRECTORY_ENV] = str(ctx.junit_dir)
    try:
        raw_results = (
            ctx.collector(selection.languages)
            if ctx.collector is not None
            else collect_results(selection.languages)
        )
    finally:
        if previous_junit_env is None:
            os.environ.pop(JUNIT_DIRECTORY_ENV, None)
        else:
            os.environ[JUNIT_DIRECTORY_ENV] = previous_junit_env

    results = normalize_results(selection.languages, raw_results)
    measured = print_summary_table(results)
    write_coverage_report(results)

    by_lang = {r.lang: r for r in results}
    need_unit = {
        lang: not _suite_ran(by_lang[lang], by_lang[lang].unit_ran)
        for lang in selection.languages
    }
    need_conf = {
        lang: not _suite_ran(by_lang[lang], by_lang[lang].conformance_ran)
        for lang in selection.languages
    }
    fallback_langs = [
        lang for lang in selection.languages if need_unit[lang] or need_conf[lang]
    ]
    test_failures.extend(
        _run_fallback_suites(fallback_langs, need_unit, need_conf, ctx)
    )

    outcome = evaluate_gate(
        selection.languages,
        results,
        baseline=baseline,
        baseline_mode=baseline_mode,
    )
    print_gate_outcome(
        outcome, measured, baseline=baseline, baseline_mode=baseline_mode
    )

    all_test_failures = [
        *test_failures,
        *(f"collector:{lang}" for lang in outcome.test_failures),
    ]
    if all_test_failures:
        print(
            f"::error::Failed test suites: {', '.join(all_test_failures)}",
            file=sys.stderr,
        )
    coverage_issues = bool(
        outcome.below_floor or outcome.unmeasured or outcome.missing_floor
    )
    if coverage_issues:
        print(
            "::error::Coverage gate failed (see coverage outcome above)",
            file=sys.stderr,
        )
    return 0 if (not all_test_failures and outcome.ok) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build and run uninstrumented core, OS-specific, or full tests."
    )
    for lang in LANGUAGES:
        parser.add_argument(f"--{lang}", default=None)
    parser.add_argument("--any", dest="any_flag", default=None)
    parser.add_argument("--suite", choices=SUITES, default="core")
    parser.add_argument("--junit-dir", type=Path, default=None)
    parser.add_argument("--coverage", action="store_true", default=False)
    parser.add_argument("--baseline", default=None)
    return parser


def main(
    arguments: Sequence[str] | None = None,
    *,
    repo_root: Path = ROOT,
    environ: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
    runner: Runner = run_captured,
    collector: Collector | None = None,
) -> int:
    options = build_parser().parse_args(arguments)
    if options.coverage and options.suite != "full":
        print("::error::--coverage requires --suite full", file=sys.stderr)
        return 2
    if options.baseline is not None and not options.coverage:
        print("::error::--baseline requires --coverage", file=sys.stderr)
        return 2
    base_env = os.environ if environ is None else environ
    try:
        selection = resolve_selection(
            {lang: getattr(options, lang) for lang in LANGUAGES},
            options.any_flag,
            base_env,
        )
        baseline = (
            _parse_baseline(options.baseline) if options.baseline is not None else {}
        )
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 2
    windows = (os.name == "nt") if is_windows is None else is_windows
    runtime_env = normalize_runtime_env(
        base_env, junit_dir=options.junit_dir, is_windows=windows
    )
    ctx = RunContext(
        suite=options.suite,
        junit_dir=options.junit_dir,
        repo_root=repo_root,
        env=runtime_env,
        is_windows=windows,
        runner=runner,
        collector=collector,
    )
    if options.coverage:
        return run_full_with_coverage(
            selection,
            ctx,
            baseline=baseline,
            baseline_mode=options.baseline is not None,
        )
    return run_core(selection, ctx)


if __name__ == "__main__":
    raise SystemExit(main())
