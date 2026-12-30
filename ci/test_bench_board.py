"""Tests for the bench performance board (shared/bench_board.py).

No walker is started and no real clock is read: the process runner, the
timer and the page-cache dropper are fakes driven from shared state.
"""

import os
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

SHARED = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED) not in sys.path:
    sys.path.insert(0, str(SHARED))

import bench  # noqa: E402
import bench_board  # noqa: E402
from process_safe import ProcessTimeout  # noqa: E402

MANIFEST = {
    "now_unix": 1_780_000_000.0,
    "period_seconds": 2_678_400,
    "win_start_unix": 1_777_321_600.0,
    "search_pattern": "ZEBRAFINCH",
    "file_count": 3,
    "archive_root": "/corpus-extra/archive",
    "codex_root": "/corpus-extra/codex",
    "empty_root": "/corpus-extra/empty",
    "codex_home": "/corpus-extra/home",
    "archive_file_count": 2,
    "codex_file_count": 4,
}
COST_OUTPUT = (
    '{"trailing_usd":1.5,"window_usd":1.0,"files_walked":3,"groups":2,'
    '"elapsed_ms":%d}\n'
)
PACE_OUTPUT = (
    '{"hourly":[0.5,1.25],"win_start":1777321600.0,"buckets":2,'
    '"files_walked":3,"elapsed_ms":%d}\n'
)
SEARCH_OUTPUT = (
    '{"type":"summary","hits":4,"sessions_matched":2,"roots_walked":1,'
    '"files_walked":5,"elapsed_ms":%d}\n'
)


@dataclass
class FakeResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class FakeClock:
    def __init__(self):
        self.seconds = 0.0

    def advance(self, seconds):
        self.seconds += seconds

    def __call__(self):
        return self.seconds


class FakeWalkers:
    """Runner that advances the fake clock by a per-binary duration."""

    def __init__(self, clock, durations, *, exit_codes=None, events=None):
        self.clock = clock
        self.durations = durations
        self.exit_codes = exit_codes or {}
        self.calls = []
        self.events = events if events is not None else []

    def __call__(self, command, environment):
        binary = command[0]
        arguments = command[1:]
        self.calls.append((binary, tuple(arguments), environment))
        self.events.append(("run", binary))
        self.clock.advance(self.durations[binary])
        code = self.exit_codes.get((binary, arguments[0]), 0)
        if code:
            return FakeResult(code, stderr="walker: unknown subcommand: x\n")
        milliseconds = int(self.durations[binary] * 1000)
        if arguments[0] == "--version":
            return FakeResult(0, stdout=f"{binary}/1.0\n")
        if arguments[0] == "pace-hourly":
            return FakeResult(0, stdout=PACE_OUTPUT % milliseconds)
        if arguments[0] == "search":
            return FakeResult(0, stdout=SEARCH_OUTPUT % milliseconds)
        return FakeResult(0, stdout=COST_OUTPUT % milliseconds)


def rows(*, cold=False):
    return bench_board.board_rows(
        MANIFEST, Path("/corpus"), cold=cold, base_environment={"PATH": "x"}
    )


BINARIES = [("main", Path("old")), ("branch", Path("new"))]


class ParseBinaryPairsTest(unittest.TestCase):
    def test_pairs_keep_order_and_names(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "a.exe"
            second = Path(directory) / "b.exe"
            first.write_bytes(b"")
            second.write_bytes(b"")
            expected = [("main", first.resolve()), ("branch", second.resolve())]
            pairs = bench_board.parse_binary_pairs(
                [f"main={first}", f"branch={second}"]
            )
        self.assertEqual(pairs, expected)

    def test_relative_binary_is_resolved_to_an_absolute_path(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("walker").write_bytes(b"")
                expected = Path("walker").resolve()
                pairs = bench_board.parse_binary_pairs(["main=./walker"])
            finally:
                os.chdir(previous)
        self.assertEqual(pairs, [("main", expected)])

    def test_rejects_malformed_duplicate_and_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "a.exe"
            binary.write_bytes(b"")
            cases = {
                "no separator": ["main"],
                "empty name": [f"={binary}"],
                "empty path": ["main="],
                "duplicate": [f"main={binary}", f"main={binary}"],
                "missing file": [f"main={Path(directory) / 'absent.exe'}"],
            }
            for label, values in cases.items():
                with self.subTest(label):
                    with self.assertRaises(bench_board.BoardError):
                        bench_board.parse_binary_pairs(values)


class BoardRowsTest(unittest.TestCase):
    def test_row_names_in_board_order(self):
        self.assertEqual(
            [row.name for row in rows()],
            [
                "cost-base",
                "cost-archive",
                "search-codex",
                "pace-hourly-warm",
                "spawn-version",
                "spawn-empty",
            ],
        )
        cold_names = [row.name for row in rows(cold=True)]
        self.assertEqual(cold_names[4], "pace-hourly-cold")
        self.assertTrue(rows(cold=True)[4].cold)

    def test_walk_rows_pin_the_manifest_clock(self):
        by_name = {row.name: row.arguments for row in rows()}
        for name in ("cost-base", "cost-archive", "spawn-empty"):
            with self.subTest(name):
                arguments = by_name[name]
                self.assertEqual(
                    arguments[:6],
                    (
                        "--period",
                        "2678400",
                        "--win-start",
                        "1777321600.0",
                        "--now",
                        "1780000000.0",
                    ),
                )
                self.assertIn("--no-config", arguments)
        pace = by_name["pace-hourly-warm"]
        self.assertEqual(pace[0], "pace-hourly")
        self.assertNotIn("--period", pace)
        self.assertEqual(
            pace[1:5], ("--win-start", "1777321600.0", "--now", "1780000000.0")
        )

    def test_roots_per_row(self):
        by_name = {row.name: row for row in rows()}
        self.assertIn(str(Path("/corpus")), by_name["cost-base"].arguments)
        archive = by_name["cost-archive"].arguments
        self.assertEqual(
            archive[archive.index("--projects-root") + 1], "/corpus-extra/empty"
        )
        self.assertEqual(
            archive[archive.index("--archive-root") + 1], "/corpus-extra/archive"
        )
        codex = by_name["search-codex"]
        self.assertIn("codex", codex.arguments)
        self.assertNotIn("--no-config", codex.arguments)
        self.assertEqual(codex.environment["HOME"], "/corpus-extra/home")
        self.assertEqual(codex.environment["USERPROFILE"], "/corpus-extra/home")
        self.assertEqual(codex.environment["PATH"], "x")
        self.assertIsNone(by_name["cost-base"].environment)


class ColdModeTest(unittest.TestCase):
    def test_cold_needs_linux_and_root(self):
        with self.assertRaises(bench_board.BoardError):
            bench_board.check_cold_allowed("win32", None)
        with self.assertRaises(bench_board.BoardError):
            bench_board.check_cold_allowed("linux", 1000)
        bench_board.check_cold_allowed("linux", 0)

    def test_cold_row_drops_caches_before_every_timed_run_and_skips_warmup(self):
        clock = FakeClock()
        events = []
        walkers = FakeWalkers(clock, {"old": 0.2, "new": 0.1}, events=events)
        cold_row = [row for row in rows(cold=True) if row.cold]
        bench_board.run_board(
            cold_row,
            BINARIES,
            2,
            runner=walkers,
            timer=clock,
            drop_caches=lambda: events.append(("drop",)),
        )
        self.assertEqual(
            events,
            [("drop",), ("run", "old"), ("drop",), ("run", "new")]
            + [("drop",), ("run", "new"), ("drop",), ("run", "old")],
        )


class RunBoardTest(unittest.TestCase):
    def run_rows(self, selected, durations, runs=3, exit_codes=None):
        clock = FakeClock()
        walkers = FakeWalkers(clock, durations, exit_codes=exit_codes)
        results = bench_board.run_board(
            selected, BINARIES, runs, runner=walkers, timer=clock
        )
        return results, walkers

    def test_medians_exclude_warmup_and_rounds_rotate(self):
        cost = [row for row in rows() if row.name == "cost-base"]
        results, walkers = self.run_rows(cost, {"old": 0.2, "new": 0.1})
        order = [call[0] for call in walkers.calls]
        self.assertEqual(
            order, ["old", "new", "old", "new", "new", "old", "old", "new"]
        )
        main_result = results["cost-base"]["main"]
        self.assertEqual(len(main_result.samples), 3)
        self.assertAlmostEqual(main_result.median(), 200.0)
        self.assertAlmostEqual(results["cost-base"]["branch"].median(), 100.0)
        self.assertEqual(main_result.walker_samples, [200, 200, 200])
        self.assertIn("files=3", main_result.headline)

    def test_usage_error_is_unsupported_and_not_retried(self):
        pace = [row for row in rows() if row.name == "pace-hourly-warm"]
        results, walkers = self.run_rows(
            pace,
            {"old": 0.2, "new": 0.1},
            exit_codes={("old", "pace-hourly"): 2},
        )
        old_calls = [call for call in walkers.calls if call[0] == "old"]
        self.assertEqual(len(old_calls), 1)
        self.assertEqual(results["pace-hourly-warm"]["main"].status, "unsupported")
        self.assertIn("unknown subcommand", results["pace-hourly-warm"]["main"].note)
        self.assertEqual(len(results["pace-hourly-warm"]["branch"].samples), 3)
        self.assertEqual(
            results["pace-hourly-warm"]["branch"].headline,
            "buckets=2 total=$1.75 files=3",
        )

    def test_other_exit_codes_and_timeouts_fail(self):
        cost = [row for row in rows() if row.name == "cost-base"]
        results, _ = self.run_rows(
            cost, {"old": 0.2, "new": 0.1}, exit_codes={("new", "--period"): 1}
        )
        self.assertEqual(results["cost-base"]["branch"].status, "failed")

        def timing_out(command, environment):
            raise ProcessTimeout(command, 1.0)

        results = bench_board.run_board(
            cost, BINARIES, 1, runner=timing_out, timer=FakeClock()
        )
        self.assertEqual(results["cost-base"]["main"].status, "failed")
        self.assertIn("timed out", results["cost-base"]["main"].note)

    def test_version_and_search_headlines(self):
        selected = [
            row for row in rows() if row.name in ("spawn-version", "search-codex")
        ]
        results, walkers = self.run_rows(selected, {"old": 0.002, "new": 0.001})
        self.assertEqual(results["spawn-version"]["main"].headline, "old/1.0")
        self.assertEqual(results["spawn-version"]["main"].walker_samples, [])
        self.assertIn("hits=4", results["search-codex"]["branch"].headline)
        codex_environments = {
            call[2]["HOME"] for call in walkers.calls if call[1][0] == "search"
        }
        self.assertEqual(codex_environments, {"/corpus-extra/home"})


class FormatBoardTest(unittest.TestCase):
    def test_table_reports_delta_against_first_binary(self):
        clock = FakeClock()
        walkers = FakeWalkers(
            clock,
            {"old": 0.2, "new": 0.15},
            exit_codes={("old", "pace-hourly"): 2},
        )
        selected = [
            row
            for row in rows()
            if row.name in ("cost-base", "pace-hourly-warm", "spawn-version")
        ]
        results = bench_board.run_board(
            selected, BINARIES, 1, runner=walkers, timer=clock
        )
        table = bench_board.format_board(results, BINARIES).splitlines()
        self.assertTrue(table[0].startswith("row"))
        cost_main, cost_branch = table[2], table[3]
        self.assertIn("200.0", cost_main)
        self.assertIn("150.0", cost_branch)
        self.assertIn("-25.0%", cost_branch)
        self.assertIn("same as main", cost_branch)
        pace_main, pace_branch = table[4], table[5]
        self.assertIn("unsupported", pace_main)
        self.assertIn("exit 2", pace_main)
        self.assertIn("n/a", pace_branch)
        self.assertIn("buckets=2", pace_branch)
        version_branch = table[7]
        self.assertIn("new/1.0", version_branch)


class BenchCommandLineTest(unittest.TestCase):
    def test_name_path_pairs_route_to_the_board(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "walker.exe"
            binary.write_bytes(b"")
            expected = binary.resolve()
            argv = ["bench.py", "--runs", "2", f"main={binary}", f"branch={binary}"]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(
                    bench, "ensure_corpus", return_value=MANIFEST
                ) as ensure,
                mock.patch.object(bench_board, "check_board_corpus"),
                mock.patch.object(
                    bench_board, "run_board_command", return_value="TABLE"
                ) as board,
                mock.patch("builtins.print") as printed,
            ):
                bench.main()
        called = board.call_args.args
        self.assertEqual(called[2], [("main", expected), ("branch", expected)])
        self.assertEqual(called[3], 2)
        self.assertFalse(called[4])
        self.assertEqual(
            ensure.call_args.kwargs, {"archive_mb": 60.0, "codex_mb": 60.0}
        )
        self.assertEqual(printed.call_args_list[-1].args, ("TABLE",))

    def test_stale_manifest_requires_explicit_regeneration(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "walker.exe"
            binary.write_bytes(b"")
            argv = ["bench.py", f"main={binary}"]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(
                    bench, "ensure_corpus", return_value={"file_count": 3}
                ) as ensure,
                mock.patch("sys.stderr") as stderr,
                self.assertRaises(SystemExit),
            ):
                bench.main()
        self.assertEqual(ensure.call_count, 1)
        self.assertIn("--regen", stderr.write.call_args.args[0])

    def test_empty_extra_roots_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "walker.exe"
            binary.write_bytes(b"")
            empty = dict(MANIFEST, archive_file_count=0, codex_file_count=0)
            argv = ["bench.py", f"main={binary}"]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(bench, "ensure_corpus", return_value=empty),
                mock.patch.object(bench_board, "run_board_command") as board,
                mock.patch("sys.stderr") as stderr,
                self.assertRaises(SystemExit),
            ):
                bench.main()
        board.assert_not_called()
        self.assertIn("--regen", stderr.write.call_args.args[0])

    def test_mixing_pairs_and_names_is_an_error(self):
        argv = ["bench.py", "rust", "main=walker.exe"]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch("sys.stderr"),
            self.assertRaises(SystemExit),
        ):
            bench.main()

    def test_board_rejects_invalid_options_before_corpus_setup(self):
        cases = (
            (["--runs", "0"], "argument --runs: must be at least 1"),
            (["--runs", "-1"], "argument --runs: must be at least 1"),
            (["--cold", "--regen"], "--cold needs root"),
        )
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "walker.exe"
            binary.touch()
            for options, message in cases:
                argv = ["bench.py", *options, f"main={binary}"]
                with (
                    self.subTest(options=options),
                    mock.patch.object(sys, "argv", argv),
                    mock.patch.object(sys, "platform", "linux"),
                    mock.patch.object(os, "geteuid", return_value=1000, create=True),
                    mock.patch.object(
                        bench,
                        "ensure_corpus",
                        side_effect=AssertionError("corpus setup started"),
                    ),
                    mock.patch.object(
                        bench_board,
                        "run_board_command",
                        side_effect=AssertionError("board run started"),
                    ),
                    mock.patch("sys.stderr") as stderr,
                ):
                    with self.assertRaises(SystemExit) as exit_context:
                        bench.main()
                    self.assertEqual(exit_context.exception.code, 2)
                    self.assertIn(message, stderr.write.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
