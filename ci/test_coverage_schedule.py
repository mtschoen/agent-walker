"""Tests for shared/coverage_schedule.py and the collector wrapper in
shared/coverage.py. No real builds run: collectors are fakes and the clock is
driven by state."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SHARED = Path(__file__).resolve().parent.parent / "shared"
sys.path.insert(0, str(SHARED))

import coverage_schedule  # noqa: E402  (needs the sys.path entry above)

spec = importlib.util.spec_from_file_location("walker_coverage", SHARED / "coverage.py")
walker_coverage = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = walker_coverage  # dataclasses resolves annotations here
spec.loader.exec_module(walker_coverage)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        return self.now


@contextlib.contextmanager
def captured():
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


class PhaseTests(unittest.TestCase):
    def test_phase_reports_elapsed_seconds_under_language_prefix(self) -> None:
        for jobs in (1, walker_coverage.DEFAULT_JOBS):
            with self.subTest(jobs=jobs), captured() as (out, err):
                clock = FakeClock()

                def work(name: str) -> str:
                    with coverage_schedule.phase("build"):
                        clock.advance(12.34)
                    coverage_schedule.warn("compiler diagnostic")
                    self.assertIn("[coverage] go: build 12.3s", out.getvalue())
                    self.assertIn("compiler diagnostic", err.getvalue())
                    return name

                coverage_schedule.run_collectors(["go"], work, jobs=jobs, clock=clock)
                self.assertIn("[coverage] go: total 12.3s", out.getvalue())
                self.assertNotIn("finished in", out.getvalue())

    def test_phase_reports_even_when_the_step_raises(self) -> None:
        clock = FakeClock()

        def work(name: str) -> None:
            with coverage_schedule.phase("build"):
                clock.advance(3)
                raise RuntimeError("boom")

        with captured() as (out, _), self.assertRaises(RuntimeError):
            coverage_schedule.run_collectors(["zig"], work, jobs=1, clock=clock)
        self.assertIn("[coverage] zig: build 3.0s", out.getvalue())


class SchedulingTests(unittest.TestCase):
    def test_sequential_returns_results_in_request_order_and_streams(self) -> None:
        order: list[str] = []

        def work(name: str) -> str:
            order.append(name)
            coverage_schedule.say(f"line from {name}")
            return name.upper()

        with captured() as (out, _):
            results = coverage_schedule.run_collectors(
                ["rust", "cpp"], work, jobs=1, clock=FakeClock()
            )
        self.assertEqual(results, ["RUST", "CPP"])
        self.assertEqual(order, ["rust", "cpp"])
        self.assertNotIn("finished in", out.getvalue())

    def test_concurrent_blocks_print_in_request_order(self) -> None:
        # The first language cannot finish until the second has, so completion
        # order is the reverse of request order.
        second_done = threading.Event()

        def work(name: str) -> str:
            coverage_schedule.say(f"[{name}] start")
            if name == "rust":
                self.assertTrue(second_done.wait(timeout=30))
            coverage_schedule.warn(f"[{name}] warning")
            coverage_schedule.say(f"[{name}] end")
            if name == "cpp":
                second_done.set()
            return name

        with captured() as (out, err):
            results = coverage_schedule.run_collectors(
                ["rust", "cpp"], work, jobs=2, clock=FakeClock()
            )
        self.assertEqual(results, ["rust", "cpp"])
        lines = [line for line in out.getvalue().splitlines() if "total" not in line]
        block_lines = [line for line in lines if line.startswith(("[rust]", "[cpp]"))]
        self.assertEqual(
            block_lines, ["[rust] start", "[rust] end", "[cpp] start", "[cpp] end"]
        )
        self.assertEqual(err.getvalue().splitlines(), ["[rust] warning", "[cpp] warning"])
        self.assertIn("[coverage] cpp: finished in", out.getvalue())

    def test_concurrent_error_replays_every_block_then_raises(self) -> None:
        def work(name: str) -> str:
            coverage_schedule.say(f"[{name}] output")
            if name == "cpp":
                raise RuntimeError("cpp exploded")
            return name

        with captured() as (out, _), self.assertRaisesRegex(RuntimeError, "exploded"):
            coverage_schedule.run_collectors(
                ["rust", "cpp", "go"], work, jobs=3, clock=FakeClock()
            )
        for name in ("rust", "cpp", "go"):
            self.assertIn(f"[{name}] output", out.getvalue())

    def test_one_job_runs_on_the_calling_thread(self) -> None:
        threads: set[int] = set()

        def work(name: str) -> str:
            threads.add(threading.get_ident())
            return name

        with captured():
            coverage_schedule.run_collectors(
                ["rust", "cpp", "go", "zig"], work, jobs=1, clock=FakeClock()
            )
        self.assertEqual(threads, {threading.get_ident()})

    def test_jobs_bounds_active_collectors(self) -> None:
        with (
            mock.patch.object(
                coverage_schedule,
                "ThreadPoolExecutor",
                wraps=coverage_schedule.ThreadPoolExecutor,
            ) as executor,
            captured(),
        ):
            coverage_schedule.run_collectors(
                ["rust", "cpp", "go"], lambda name: name, jobs=2, clock=FakeClock()
            )
        executor.assert_called_once_with(max_workers=2)


class MainTests(unittest.TestCase):
    def test_duplicate_languages_are_collected_once_in_first_occurrence_order(self) -> None:
        selected = []

        def fake_run_collectors(names, work, *, jobs):
            selected.extend(names)
            return [
                walker_coverage.Result(
                    name, "statements", 1, 1, [], conformance_ok=True
                )
                for name in names
            ]

        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(
                    walker_coverage, "sys", mock.Mock(argv=["coverage.py", "go", "rust", "go"])
                ),
                mock.patch.object(walker_coverage, "COVERAGE_DIR", Path(tmp)),
                mock.patch.object(walker_coverage, "run_collectors", fake_run_collectors),
                mock.patch.object(walker_coverage, "write_report"),
                captured(),
            ):
                self.assertEqual(walker_coverage.main(), 0)
        self.assertEqual(selected, ["go", "rust"])


class CollectLanguageTests(unittest.TestCase):
    def test_failed_command_becomes_a_skipped_result_with_output_logged(self) -> None:
        error = subprocess.CalledProcessError(
            2, ["cmake"], output="compile output", stderr="link error"
        )

        def failing() -> None:
            raise error

        original = walker_coverage.COLLECTORS["cpp"]
        walker_coverage.COLLECTORS["cpp"] = failing
        try:
            with captured() as (_, err):
                result = walker_coverage.collect_language("cpp")
        finally:
            walker_coverage.COLLECTORS["cpp"] = original
        self.assertEqual(result.total, 0)
        self.assertIn("collection error", result.note)
        self.assertIn("compile output", err.getvalue())
        self.assertIn("link error", err.getvalue())


if __name__ == "__main__":
    unittest.main()
