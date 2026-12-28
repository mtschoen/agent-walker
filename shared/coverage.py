#!/usr/bin/env python3
"""Coverage orchestrator for agent-walker's four implementations.

Builds each implementation in an *instrumented* mode, drives the existing
``conformance.py`` harness against the instrumented binary (so every walker
subprocess emits coverage data), then collects per-language line coverage and
writes ``TEST-REPORT.md`` at the repo root.

The conformance harness runs the binary as a subprocess inheriting our
environment, so we hook coverage in by (a) setting the right env vars
(``LLVM_PROFILE_FILE``, ``GOCOVERDIR``, …) and (b) pointing the harness at the
instrumented build via ``WALKER_BIN_<LANG>`` (see ``conformance.find_binary``).

Per-language mechanism:

    rust -> cargo-llvm-cov, "external test" show-env workflow. Binary lands at
            the normal rust/target/release/walker path.
    cpp  -> clang -fprofile-instr-generate -fcoverage-mapping (WALKER_COVERAGE
            CMake option), separate cpp/build-cov tree; llvm-profdata + llvm-cov.
            Vendored simdjson (build/_deps) excluded from the denominator.
    go   -> `go build -cover` into go/walker-cov; GOCOVERDIR per run; go tool
            covdata textfmt -> statement counts.
    zig  -> LLVM-backend Debug build (`-Dcoverage=true`; the default self-hosted
            backend emits DWARF kcov cannot parse), run under a DWARF5-capable
            kcov (see find_kcov). Each invocation writes coverage to its own
            output directory; the collector merges them after conformance.

Usage:
    python shared/coverage.py [rust cpp go zig] [--baseline rust=99.6,...]
                              [--sequential | --jobs N] [--junit-dir DIR]

--junit-dir writes DIR/conformance-<lang>.junit.xml for each language's run,
and DIR/unit-<lang>.junit.xml for the Rust, C++ and Go unit tests.

Languages run concurrently by default (one worker each); each language's
output is printed as one block, in request order, with per-phase timings.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from coverage_common import (
    ALL_LANGS,
    COVERAGE_DIR,
    JUNIT_DIRECTORY_ENV,
    Result,
)
from coverage_cpp import (  # noqa: F401  (re-exported for ci/test_coverage_schedule.py)
    cov_cpp,
    fetchcontent_source_arguments,
    vendored_source_pattern,
)
from coverage_go import cov_go
import coverage_report
from coverage_report import cumulative_percent, write_report
from coverage_rust import cov_rust
from coverage_schedule import run_collectors, warn
from coverage_zig import cov_zig

COLLECTORS = {"rust": cov_rust, "cpp": cov_cpp, "go": cov_go, "zig": cov_zig}


@dataclass(frozen=True)
class GateOutcome:
    test_failures: tuple[str, ...]
    below_floor: tuple[tuple[str, float, float], ...]
    unmeasured: tuple[tuple[str, str], ...]
    missing_floor: tuple[tuple[str, float, int, int, str], ...]

    @property
    def ok(self) -> bool:
        return not (
            self.test_failures
            or self.below_floor
            or self.unmeasured
            or self.missing_floor
        )


def _parse_baseline(spec: str) -> dict[str, float]:
    """Parse `rust=97.47,cpp=98.40,...` into a {lang: percent} threshold map."""
    out: dict[str, float] = {}
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        lang, _, pct = part.partition("=")
        lang = lang.strip()
        if lang not in ALL_LANGS:
            raise ValueError(f"unknown lang in --baseline: {lang!r}")
        out[lang] = float(pct.strip())
    return out


# Upper bound on languages collected at once. The four collectors share no
# mutable state (each owns its build tree and coverage directory; conformance.py
# works in per-call temporary directories), so by default they all run together.
# `--sequential` (or `--jobs 1`) restores one-at-a-time execution.
DEFAULT_JOBS = len(ALL_LANGS)


def _take_run_options(args: list[str]) -> tuple[list[str], int]:
    """Consume the scheduling and output flags; return the rest and the job count.

    `--junit-dir DIR` is applied here, through the environment the collectors
    hand to conformance.py.
    """
    jobs = DEFAULT_JOBS
    if "--sequential" in args:
        args = [a for a in args if a != "--sequential"]
        jobs = 1
    if "--jobs" in args:
        i = args.index("--jobs")
        if i + 1 >= len(args) or not args[i + 1].isdigit() or int(args[i + 1]) < 1:
            raise ValueError("--jobs needs a positive integer")
        jobs = int(args[i + 1])
        args = args[:i] + args[i + 2 :]
    if "--junit-dir" in args:
        i = args.index("--junit-dir")
        if i + 1 >= len(args):
            raise ValueError("--junit-dir needs a directory")
        os.environ[JUNIT_DIRECTORY_ENV] = str(Path(args[i + 1]).resolve())
        args = args[:i] + args[i + 2 :]
    return args, jobs


def collect_language(lang: str) -> Result:
    """Run one language's collector, turning a failed command or absent result
    into an explicit unmeasured Result whose captured output reaches the log."""
    try:
        result = COLLECTORS[lang]()
    except subprocess.CalledProcessError as exc:
        # run() captures stdout/stderr by default - surface them so the
        # CI log actually shows the underlying compile/link/test failure
        # rather than just the bare exception message.
        warn(f"[coverage] {lang}: command failed: {exc}")
        stdout = (exc.stdout or "").strip() if isinstance(exc.stdout, str) else ""
        stderr = (exc.stderr or "").strip() if isinstance(exc.stderr, str) else ""
        if stdout:
            warn(f"[coverage] {lang}: captured stdout:\n{stdout}")
        if stderr:
            warn(f"[coverage] {lang}: captured stderr:\n{stderr}")
        return Result(
            lang,
            "lines",
            0,
            0,
            note=f"collection error: {exc}",
            conformance_ran=False,
            unit_ran=False,
        )
    if result is None:
        return Result(
            lang,
            "lines",
            0,
            0,
            note="collector returned no result (tool or manifest unavailable)",
            conformance_ran=False,
            unit_ran=False,
        )
    return result


def normalize_results(
    langs: Sequence[str], raw_results: Sequence[Result | None]
) -> list[Result]:
    """Ensure every requested language has a Result entry, in request order."""
    by_lang: dict[str, Result] = {}
    for idx, item in enumerate(raw_results):
        if item is not None:
            by_lang[item.lang] = item
        elif idx < len(langs):
            lang = langs[idx]
            by_lang[lang] = Result(
                lang,
                "lines",
                0,
                0,
                note="collector returned no result (tool or manifest unavailable)",
                conformance_ran=False,
                unit_ran=False,
            )
    ordered: list[Result] = []
    for lang in langs:
        if lang in by_lang:
            ordered.append(by_lang[lang])
        else:
            ordered.append(
                Result(
                    lang,
                    "lines",
                    0,
                    0,
                    note="collector returned no result (tool or manifest unavailable)",
                    conformance_ran=False,
                    unit_ran=False,
                )
            )
    return ordered


def collect_results(
    langs: Sequence[str],
    *,
    jobs: int = DEFAULT_JOBS,
    collect_fn: Callable[[str], Result | None] | None = None,
) -> list[Result]:
    """Clear stale summary output, run collectors, and account for every lang."""
    COVERAGE_DIR.mkdir(exist_ok=True)
    if coverage_report.SUMMARY.is_file():
        coverage_report.SUMMARY.unlink()
    raw = run_collectors(list(langs), collect_fn or collect_language, jobs=jobs)
    return normalize_results(langs, raw)


def evaluate_gate(
    langs: Sequence[str],
    results: Sequence[Result],
    *,
    baseline: Mapping[str, float],
    baseline_mode: bool,
) -> GateOutcome:
    """Evaluate test, floor, measurement, and pending-floor outcomes separately."""
    by_lang = {r.lang: r for r in results}
    checked_langs = list(dict.fromkeys([*langs, *baseline.keys()]))
    test_failures: list[str] = []
    below_floor: list[tuple[str, float, float]] = []
    unmeasured: list[tuple[str, str]] = []
    missing_floor: list[tuple[str, float, int, int, str]] = []

    for lang in checked_langs:
        result = by_lang.get(lang)
        if result is None:
            unmeasured.append((lang, "no coverage result"))
            continue
        if result.tests_failed:
            test_failures.append(lang)
        if result.total <= 0:
            reason = result.note or "no coverage measurement"
            unmeasured.append((lang, reason))
            continue
        if baseline_mode:
            if lang not in baseline:
                missing_floor.append(
                    (lang, result.percent, result.covered, result.total, result.metric)
                )
            elif round(result.percent, 2) < baseline[lang]:
                below_floor.append((lang, result.percent, baseline[lang]))
        elif result.covered < result.total:
            below_floor.append((lang, result.percent, 100.0))

    return GateOutcome(
        test_failures=tuple(test_failures),
        below_floor=tuple(below_floor),
        unmeasured=tuple(unmeasured),
        missing_floor=tuple(missing_floor),
    )


def print_summary_table(results: Sequence[Result]) -> list[Result]:
    for r in results:
        if r.total:
            print(
                f"[coverage] {r.lang}: {r.percent:.2f}% ({r.covered}/{r.total} {r.metric})"
            )

    print("\n" + "=" * 60)
    for r in results:
        if r.total:
            print(
                f"  {r.lang:<6} {r.percent:6.2f}%  ({r.covered}/{r.total} {r.metric})"
            )
        else:
            print(f"  {r.lang:<6}  not measured - {r.note}")
    measured = [r for r in results if r.total > 0]
    if measured:
        cum_pct, cum_cov, cum_tot = cumulative_percent(measured)
        print(
            f"  {'cum.':<6} {cum_pct:6.2f}%  ({cum_cov}/{cum_tot} pooled across {len(measured)} impls)"
        )
    print("=" * 60)
    return measured


def print_gate_outcome(
    outcome: GateOutcome,
    measured: Sequence[Result],
    *,
    baseline: Mapping[str, float],
    baseline_mode: bool,
) -> None:
    if outcome.test_failures:
        print(
            f"\n[coverage] TEST FAILURES: conformance, native tests, or build failed "
            f"for: {', '.join(outcome.test_failures)}"
        )
    if outcome.below_floor:
        label = "BELOW FLOOR" if baseline_mode else "BELOW 100%"
        print(f"\n[coverage] {label}:")
        for lang, got, want in outcome.below_floor:
            print(f"  {lang}: {got:.4f}% < floor {want:.2f}%")
    if outcome.unmeasured:
        print("\n[coverage] NOT MEASURED:")
        for lang, reason in outcome.unmeasured:
            req = (
                f" (floor requires {baseline[lang]:.2f}%)"
                if baseline_mode and lang in baseline
                else ""
            )
            print(f"  {lang}: not measured{req} - {reason}")
    if outcome.missing_floor:
        print("\n[coverage] FLOOR PENDING (measured, no adopted floor):")
        for lang, pct, cov, tot, metric in outcome.missing_floor:
            print(
                f"  {lang}: {pct:.2f}% ({cov}/{tot} {metric}) - floor pending (no adopted floor)"
            )
    if not outcome.ok:
        if measured:
            cum_pct, cum_cov, cum_tot = cumulative_percent(list(measured))
            print(
                f"[coverage] cumulative: {cum_pct:.2f}% line/statement coverage "
                f"({cum_cov}/{cum_tot} pooled across {len(measured)} impls)"
            )
        return
    if baseline_mode and measured:
        cum_pct, cum_cov, cum_tot = cumulative_percent(list(measured))
        print(
            f"\n[coverage] all impls at or above documented floor "
            f"(cumulative {cum_pct:.2f}% - {cum_cov}/{cum_tot} pooled across {len(measured)} impls)."
        )


def main() -> int:
    # Optional `--baseline rust=99.64,cpp=100.00,go=99.62,zig=100.00` flag
    # (or `--baseline ""` when floors are not yet adopted for this OS).
    # When supplied, gate on per-impl floors instead of strict 100%.
    args = sys.argv[1:]
    baseline: dict[str, float] = {}
    baseline_mode = False
    if "--baseline" in args:
        i = args.index("--baseline")
        if i + 1 >= len(args):
            sys.stderr.write("--baseline needs a value (e.g. rust=99.64,cpp=100.00)\n")
            return 2
        baseline = _parse_baseline(args[i + 1])
        baseline_mode = True
        args = args[:i] + args[i + 2 :]

    try:
        args, jobs = _take_run_options(args)
    except ValueError as error:
        sys.stderr.write(f"{error}\n")
        return 2

    langs = list(dict.fromkeys(a for a in args if a in ALL_LANGS)) or ALL_LANGS
    results = collect_results(langs, jobs=jobs)
    measured = print_summary_table(results)
    write_report(results)

    outcome = evaluate_gate(
        langs, results, baseline=baseline, baseline_mode=baseline_mode
    )
    print_gate_outcome(
        outcome, measured, baseline=baseline, baseline_mode=baseline_mode
    )
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    sys.exit(main())
