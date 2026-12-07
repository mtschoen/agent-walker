"""Performance board: fixed rows, explicit binaries, interleaved medians.

`bench.py --board` (or any `name=path` binary argument) lands here. The board
times a fixed set of rows that cover the walker's newer capabilities against
the seeded perf corpus (`generate_perf_corpus.py`). Cost, pace and empty-root
rows pin the manifest's clock (`--now`, `--win-start`, `--period`) so reruns
compare:

    cost-base         cost over the base corpus
    cost-archive      cost over the .jsonl.zst archive root only
    search-codex      search over the Codex sessions root only (Codex roots
                      count for search alone, see SPEC.md "Roots")
    pace-hourly-warm  pace-hourly over the base corpus, page cache warm
    pace-hourly-cold  the same with the page cache dropped before every run
                      (opt-in --cold, Linux as root only; never escalates)
    spawn-version     --version, the process start floor
    spawn-empty       cost against an empty root, the walk-setup floor

Protocol: one untimed warm-up per (row, binary) for warm rows, then `runs`
interleaved rounds whose start binary rotates each round; the table reports
median milliseconds and the delta against the first-named binary. A binary
that rejects a row's arguments with a usage error (exit 2, for example an
older build without `pace-hourly`) is reported as unsupported, not a crash.

The process runner, the timer and the cache dropper are injected so tests
never start a walker or read a real clock. Results are advisory only.
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

import bench
from bench import summarize
from perf_corpus_roots import extra_root_paths
from process_safe import ProcessTimeout, run_captured

USAGE_ERROR_EXIT = 2
RUN_TIMEOUT_SECONDS = 120.0


class BoardError(Exception):
    """A board precondition failed (bad binary pair, cold mode not allowed)."""


class CompletedRun(Protocol):
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list, "dict | None"], CompletedRun]


@dataclass(frozen=True)
class BoardRow:
    name: str
    arguments: tuple
    headline_kind: str
    environment: dict | None = None
    cold: bool = False


@dataclass
class RowResult:
    status: str = "ok"  # ok | unsupported | failed
    samples: list = field(default_factory=list)
    walker_samples: list = field(default_factory=list)
    headline: str = ""
    note: str = ""

    def median(self):
        return statistics.median(self.samples) if self.samples else None


def parse_binary_pairs(values: list) -> list:
    """Turn `name=path` arguments into an ordered [(name, Path)] list."""
    pairs, seen = [], set()
    for value in values:
        name, separator, path_text = value.partition("=")
        if not separator or not name or not path_text:
            raise BoardError(f"expected name=path, got {value!r}")
        if name in seen:
            raise BoardError(f"binary name {name!r} given twice")
        path = Path(path_text)
        if not path.is_file():
            raise BoardError(f"{name}: no binary at {path}")
        seen.add(name)
        pairs.append((name, path.resolve()))
    return pairs


def check_board_corpus(manifest: dict, corpus_dir: Path) -> None:
    if not all(
        manifest.get(key, 0) > 0 for key in ("archive_file_count", "codex_file_count")
    ):
        raise BoardError(
            "missing or empty archive/Codex workloads; use a fresh --corpus path (--regen is refused while <corpus>-extra exists; move it aside first)"
        )
    expected = extra_root_paths(corpus_dir.with_name(corpus_dir.name + "-extra"))
    expected["beacon_latest_root"] = str(
        corpus_dir.with_name(corpus_dir.name + "-beacons")
    )
    remedy = "regenerate at a fresh --corpus path (the recorded paths are absolute)"
    for key, path in expected.items():
        if manifest.get(key) != path or not Path(path).is_dir():
            raise BoardError(f"stale or missing {key}: expected {path}; {remedy}")
    config_path = Path(expected["codex_home"]) / ".claude" / "walker-roots.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BoardError(f"cannot read {config_path}; {remedy}") from error
    if config != {"extra_roots": [{"path": expected["codex_root"], "format": "codex"}]}:
        raise BoardError(
            f"{config_path} does not select this corpus's Codex root; {remedy}"
        )


def codex_environment(home: str, base: dict) -> dict:
    """Child environment whose home holds the walker-roots.json naming the
    Codex root (Windows reads USERPROFILE first, other platforms HOME)."""
    environment = dict(base)
    environment["HOME"] = home
    environment["USERPROFILE"] = home
    return environment


def board_rows(
    manifest: dict, corpus_dir: Path, *, cold: bool, base_environment: dict
) -> list:
    clock = (
        "--period",
        str(int(manifest["period_seconds"])),
        "--win-start",
        repr(float(manifest["win_start_unix"])),
        "--now",
        repr(float(manifest["now_unix"])),
    )
    pace_clock = clock[2:]  # pace-hourly takes no --period
    base_root = ("--projects-root", str(corpus_dir), "--no-config")
    empty_root = ("--projects-root", manifest["empty_root"], "--no-config")
    pace = ("pace-hourly",) + pace_clock + base_root
    rows = [
        BoardRow("cost-base", clock + base_root, "cost"),
        BoardRow(
            "cost-archive",
            clock + empty_root + ("--archive-root", manifest["archive_root"]),
            "cost",
        ),
        BoardRow(
            "search-codex",
            (
                "search",
                manifest["search_pattern"],
                "--count-only",
                "--format",
                "jsonl",
                "--transcript-format",
                "codex",
                "--projects-root",
                manifest["empty_root"],
            ),
            "search",
            environment=codex_environment(manifest["codex_home"], base_environment),
        ),
        BoardRow("pace-hourly-warm", pace, "pace-hourly"),
    ]
    if cold:
        rows.append(BoardRow("pace-hourly-cold", pace, "pace-hourly", cold=True))
    rows.append(BoardRow("spawn-version", ("--version",), "version"))
    rows.append(BoardRow("spawn-empty", clock + empty_root, "cost"))
    return rows


def check_cold_allowed(platform: str, effective_user_id) -> None:
    """Cold rows drop the page cache, which needs Linux and root. Refuse
    rather than escalate or prompt."""
    if platform != "linux":
        raise BoardError("--cold needs Linux (drop_caches); report warm rows here")
    if effective_user_id != 0:
        raise BoardError(
            "--cold needs root to write /proc/sys/vm/drop_caches; run the bench "
            "as root (it never escalates or prompts)"
        )


def drop_page_cache() -> None:  # pragma: no cover - needs Linux as root
    os.sync()
    with open("/proc/sys/vm/drop_caches", "w", encoding="ascii") as handle:
        handle.write("3\n")


def default_runner(command: list, environment) -> CompletedRun:
    return run_captured(
        command,
        timeout=RUN_TIMEOUT_SECONDS,
        encoding="utf-8",
        errors="replace",
        env=environment,
    )


def headline(kind: str, stdout: str):
    """(walker_ms, headline) for one run's stdout."""
    if kind == "version":
        return None, stdout.strip()
    if kind == "pace-hourly":
        lines = [line for line in stdout.splitlines() if line.strip()]
        try:
            payload = json.loads(lines[-1])
        except (ValueError, IndexError):
            return None, ""
        total = sum(payload.get("hourly") or [])
        return payload.get("elapsed_ms"), (
            f"buckets={payload.get('buckets')} total=${total:.2f} "
            f"files={payload.get('files_walked', 0)}"
        )
    return summarize(kind, stdout)


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip() and not line.startswith("WARNING:"):
            return line.strip()[:120]
    return ""


def _attempt(row, binary, runner, timer, result: RowResult, *, timed: bool):
    command = [str(binary)] + list(row.arguments)
    started = timer()
    try:
        completed = runner(command, row.environment)
    except ProcessTimeout:
        result.status, result.note = (
            "failed",
            f"timed out after {RUN_TIMEOUT_SECONDS:.0f}s",
        )
        return
    except OSError as error:
        result.status, result.note = "failed", str(error)
        return
    elapsed_ms = (timer() - started) * 1000
    if completed.returncode != 0:
        result.status = (
            "unsupported" if completed.returncode == USAGE_ERROR_EXIT else "failed"
        )
        result.note = f"exit {completed.returncode}: {_first_line(completed.stderr)}"
        return
    walker_ms, result.headline = headline(row.headline_kind, completed.stdout)
    if timed:
        result.samples.append(elapsed_ms)
        if walker_ms is not None:
            result.walker_samples.append(walker_ms)


def run_board(
    rows: list,
    binaries: list,
    runs: int,
    *,
    runner: Runner = default_runner,
    timer: Callable[[], float] = time.perf_counter,  # noqa: TID251 - benchmark default
    drop_caches: Callable[[], None] = drop_page_cache,
    progress: Callable[[str], None] = lambda message: None,
) -> dict:
    """Time every row for every binary; return {row: {binary: RowResult}}."""
    results: dict = {}
    for row in rows:
        progress(f"row {row.name}")
        per_binary = {name: RowResult() for name, _ in binaries}
        results[row.name] = per_binary
        if not row.cold:
            for name, binary in binaries:
                _attempt(row, binary, runner, timer, per_binary[name], timed=False)
        for round_index in range(runs):
            shift = round_index % len(binaries)
            for name, binary in binaries[shift:] + binaries[:shift]:
                if per_binary[name].status != "ok":
                    continue
                if row.cold:
                    drop_caches()
                _attempt(row, binary, runner, timer, per_binary[name], timed=True)
    return results


def format_board(results: dict, binaries: list) -> str:
    """Fixed-width table: one line per (row, binary), deltas vs the first."""
    first = binaries[0][0]
    name_width = max([len("binary")] + [len(name) for name, _ in binaries])
    header = (
        f"{'row':<18} {'binary':<{name_width}} {'median_ms':>10} "
        f"{'delta':>9} {'walker_ms':>10}  output"
    )
    lines = [header, "-" * len(header)]
    for row_name, per_binary in results.items():
        reference = per_binary[first]
        reference_median = reference.median() if reference.status == "ok" else None
        for index, (name, _) in enumerate(binaries):
            result = per_binary[name]
            label = row_name if index == 0 else ""
            if result.status != "ok":
                lines.append(
                    f"{label:<18} {name:<{name_width}} {result.status:>10} "
                    f"{'':>9} {'':>10}  {result.note}"
                )
                continue
            median = result.median()
            if name == first:
                delta = "-"
            elif reference_median:
                delta = f"{(median - reference_median) / reference_median * 100:+.1f}%"
            else:
                delta = "n/a"
            walker = (
                f"{statistics.median(result.walker_samples):.0f}"
                if result.walker_samples
                else "-"
            )
            output = result.headline
            if name != first and reference.status == "ok":
                if result.headline == reference.headline:
                    output = f"same as {first}"
            lines.append(
                f"{label:<18} {name:<{name_width}} {median:>10.1f} "
                f"{delta:>9} {walker:>10}  {output}"
            )
    return "\n".join(lines)


def run_board_command(manifest, corpus_dir, binaries, runs, cold, emit) -> str:
    """Real runner and timer; `emit` reports progress (bench.py owns stdout)."""
    rows = board_rows(
        manifest, corpus_dir, cold=cold, base_environment=dict(os.environ)
    )
    results = run_board(
        rows,
        binaries,
        runs,
        progress=lambda message: emit(f"  {message}"),
    )
    return format_board(results, binaries)


def add_board_arguments(parser) -> None:
    """bench.py flags that select the board."""
    parser.add_argument(
        "--board",
        action="store_true",
        help="Run the performance board (implied by name=path arguments)",
    )
    parser.add_argument(
        "--cold",
        action="store_true",
        help="Board only: add a pace-hourly row with the page cache dropped "
        "before every run (Linux as root; never escalates)",
    )


def _board_binaries(langs: list, pair_arguments: list, emit) -> list:
    if pair_arguments:
        return parse_binary_pairs(pair_arguments)
    binaries = []
    for lang in langs or list(bench.CANDIDATES.keys()):
        binary = bench.find_binary(lang)
        if binary is None:
            emit(f"  {lang:18s}  SKIP  no binary")
            continue
        binaries.append((lang, binary))
    return binaries


def board_main(parser, args, pair_arguments: list, emit) -> None:
    """bench.py's board path: resolve binaries and corpus, emit the table."""
    if args.live:
        parser.error("the board runs on the synthetic corpus only, not --live")
    if pair_arguments and len(pair_arguments) != len(args.langs):
        parser.error("mix of name=path and plain impl names; use one form")
    if args.runs < 1:
        parser.error("--runs must be positive for the board")
    try:
        if args.cold:
            geteuid = getattr(os, "geteuid", None)
            check_cold_allowed(sys.platform, geteuid() if geteuid else None)
        binaries = _board_binaries(args.langs, pair_arguments, emit)
        if not binaries:
            raise BoardError("no binaries to bench")
        manifest = bench.ensure_corpus(
            args.corpus,
            args.target_mb,
            args.regen,
            archive_mb=60.0,
            codex_mb=60.0,
        )
        corpus_dir = args.corpus.resolve()
        check_board_corpus(manifest, corpus_dir)
        emit(
            f"Board  --  corpus {args.corpus} ({manifest['file_count']} files), "
            f"{args.runs} interleaved runs per binary, median wall ms"
        )
        emit(
            run_board_command(
                manifest, corpus_dir, binaries, args.runs, args.cold, emit
            )
        )
    except BoardError as error:
        parser.error(str(error))
