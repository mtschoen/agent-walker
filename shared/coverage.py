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
from coverage_report import cumulative_percent, write_report
from coverage_rust import cov_rust
from coverage_schedule import run_collectors, warn
from coverage_zig import cov_zig

COLLECTORS = {"rust": cov_rust, "cpp": cov_cpp, "go": cov_go, "zig": cov_zig}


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


def collect_language(lang: str) -> Result | None:
    """Run one language's collector, turning a failed command into a skipped
    result whose captured output reaches the log."""
    try:
        return COLLECTORS[lang]()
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
        return Result(lang, "lines", 0, 0, note=f"collection error: {exc}")


def main() -> int:
    # Optional `--baseline rust=97.47,cpp=98.40,go=96.73,zig=93.63` flag.
    # When supplied, gate on per-impl regression instead of strict 100%;
    # this is the Phase 4 CI gate locking in the documented baseline until
    # the remaining COVERAGE-PLAN items (4, 6) close the gap to 100%.
    args = sys.argv[1:]
    baseline: dict[str, float] = {}
    if "--baseline" in args:
        i = args.index("--baseline")
        if i + 1 >= len(args):
            sys.stderr.write("--baseline needs a value (e.g. rust=97.47,cpp=98.40)\n")
            return 2
        baseline = _parse_baseline(args[i + 1])
        args = args[:i] + args[i + 2 :]

    try:
        args, jobs = _take_run_options(args)
    except ValueError as error:
        sys.stderr.write(f"{error}\n")
        return 2

    langs = list(dict.fromkeys(a for a in args if a in ALL_LANGS)) or ALL_LANGS
    COVERAGE_DIR.mkdir(exist_ok=True)
    results = [
        r for r in run_collectors(langs, collect_language, jobs=jobs) if r is not None
    ]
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
            print(f"  {r.lang:<6}  skipped — {r.note}")
    measured = [r for r in results if r.total > 0]
    if measured:
        cum_pct, cum_cov, cum_tot = cumulative_percent(measured)
        print(
            f"  {'cum.':<6} {cum_pct:6.2f}%  ({cum_cov}/{cum_tot} pooled across {len(measured)} impls)"
        )
    print("=" * 60)

    write_report(results)

    # A failing conformance run or native test suite fails the gate in EVERY
    # mode, before any percentage comparison. The percentage paths below once
    # masked a real cargo-test failure: floors were met, so --baseline
    # returned 0 with "cargo test FAILED" sitting in the log.
    failing = [r.lang for r in measured if not r.conformance_ok]
    if failing:
        print(
            f"\n[coverage] GATE FAILED: conformance or native tests failed "
            f"for: {', '.join(failing)}"
        )
        return 1

    if baseline:
        # Compare on the rounded percent shown in TEST-REPORT.md so a threshold
        # of "97.47" matches the report value, not the unrounded 97.4683... .
        regressions: list[tuple[str, float, float]] = []
        missing: list[str] = []
        for lang, want in baseline.items():
            r = next((x for x in measured if x.lang == lang), None)
            if r is None:
                # An impl listed in baseline but with no result row (build
                # failed / tool missing / skipped) MUST fail the gate. The
                # earlier silent-pass bug let cpp slip through after its
                # cmake build errored out.
                missing.append(lang)
                continue
            if round(r.percent, 2) < want:
                regressions.append((lang, r.percent, want))
        if regressions or missing:
            print("\n[coverage] BASELINE GATE FAILED:")
            for lang in missing:
                note = next((r.note for r in results if r.lang == lang), "")
                print(
                    f"  {lang}: no coverage result (gate requires {baseline[lang]:.2f}%) — {note}"
                )
            for lang, got, want in regressions:
                print(f"  {lang}: {got:.4f}% < baseline {want:.2f}%")
            if measured:
                cum_pct, cum_cov, cum_tot = cumulative_percent(measured)
                print(
                    f"[coverage] cumulative: {cum_pct:.2f}% line/statement coverage "
                    f"({cum_cov}/{cum_tot} pooled across {len(measured)} impls)"
                )
            return 1
        cum_pct, cum_cov, cum_tot = cumulative_percent(measured)
        print(
            f"\n[coverage] all impls at or above documented baseline "
            f"(cumulative {cum_pct:.2f}% — {cum_cov}/{cum_tot} pooled across {len(measured)} impls)."
        )
        return 0

    all_100 = bool(measured) and all(r.covered == r.total for r in measured)
    return 0 if all_100 else 1


if __name__ == "__main__":
    sys.exit(main())
