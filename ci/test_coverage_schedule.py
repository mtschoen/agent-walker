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
import types
import unittest
from pathlib import Path
from unittest import mock

SHARED = Path(__file__).resolve().parent.parent / "shared"
sys.path.insert(0, str(SHARED))

import coverage_cpp  # noqa: E402  (needs the sys.path entry above)
import coverage_report  # noqa: E402
import coverage_schedule  # noqa: E402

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
        self.assertEqual(
            err.getvalue().splitlines(), ["[rust] warning", "[cpp] warning"]
        )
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
    def _run_main(
        self,
        argv: list[str],
        fake_results: list[walker_coverage.Result | None],
    ) -> tuple[int, str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "TEST-REPORT.md"
            summary = root / "summary.json"
            with (
                mock.patch.object(
                    walker_coverage,
                    "sys",
                    mock.Mock(
                        argv=["coverage.py", *argv],
                        stdout=sys.stdout,
                        stderr=sys.stderr,
                    ),
                ),
                mock.patch.object(walker_coverage, "COVERAGE_DIR", root),
                mock.patch.object(
                    walker_coverage,
                    "run_collectors",
                    lambda _names, _work, *, jobs: list(fake_results),
                ),
                mock.patch.multiple(
                    coverage_report,
                    REPORT=report,
                    SUMMARY=summary,
                    git_describe=lambda: ("deadbee", "main"),
                ),
                captured() as (out, err),
            ):
                rc = walker_coverage.main()
        return rc, out.getvalue(), err.getvalue()

    def test_duplicate_languages_are_collected_once_in_first_occurrence_order(
        self,
    ) -> None:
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
                    walker_coverage,
                    "sys",
                    mock.Mock(argv=["coverage.py", "go", "rust", "go"]),
                ),
                mock.patch.object(walker_coverage, "COVERAGE_DIR", Path(tmp)),
                mock.patch.object(
                    walker_coverage, "run_collectors", fake_run_collectors
                ),
                mock.patch.object(walker_coverage, "write_report"),
                captured(),
            ):
                self.assertEqual(walker_coverage.main(), 0)
        self.assertEqual(selected, ["go", "rust"])

    def test_four_measurements_at_exact_rounded_floors_pass(self) -> None:
        results = [
            walker_coverage.Result(
                "rust", "lines", 9964, 10000, conformance_ok=True, conformance_passed=5
            ),
            walker_coverage.Result(
                "cpp", "lines", 1000, 1000, conformance_ok=True, conformance_passed=5
            ),
            walker_coverage.Result(
                "go",
                "statements",
                9962,
                10000,
                conformance_ok=True,
                conformance_passed=5,
            ),
            walker_coverage.Result(
                "zig", "lines", 1000, 1000, conformance_ok=True, conformance_passed=5
            ),
        ]
        rc, out, _ = self._run_main(
            ["--baseline", "rust=99.64,cpp=100.00,go=99.62,zig=100.00"],
            results,
        )
        self.assertEqual(rc, 0, out)

    def test_below_floor_fails_and_reports_regression(self) -> None:
        results = [
            walker_coverage.Result(
                "rust", "lines", 9960, 10000, conformance_ok=True, conformance_passed=5
            ),
            walker_coverage.Result(
                "cpp", "lines", 1000, 1000, conformance_ok=True, conformance_passed=5
            ),
            walker_coverage.Result(
                "go",
                "statements",
                9962,
                10000,
                conformance_ok=True,
                conformance_passed=5,
            ),
            walker_coverage.Result(
                "zig", "lines", 1000, 1000, conformance_ok=True, conformance_passed=5
            ),
        ]
        rc, out, _ = self._run_main(
            ["--baseline", "rust=99.64,cpp=100.00,go=99.62,zig=100.00"],
            results,
        )
        self.assertEqual(rc, 1)
        self.assertIn("rust", out)
        self.assertIn("99.64", out)

    def test_absent_or_zero_total_fails_strict_mode_when_subset_is_100(self) -> None:
        results = [
            walker_coverage.Result(
                "rust", "lines", 10, 10, conformance_ok=True, conformance_passed=1
            ),
            None,
            walker_coverage.Result(
                "go", "statements", 10, 10, conformance_ok=True, conformance_passed=1
            ),
            walker_coverage.Result("zig", "lines", 0, 0, note="no kcov"),
        ]
        rc, out, _ = self._run_main([], results)
        self.assertEqual(rc, 1)
        self.assertIn("cpp", out)
        self.assertIn("zig", out)

    def test_positive_measurement_with_no_approved_floor_never_passes(self) -> None:
        results = [
            walker_coverage.Result(
                "rust", "lines", 95, 100, conformance_ok=True, conformance_passed=5
            ),
            walker_coverage.Result(
                "cpp", "lines", 0, 0, note="not supported on Windows"
            ),
            walker_coverage.Result(
                "go", "statements", 99, 100, conformance_ok=True, conformance_passed=5
            ),
            walker_coverage.Result("zig", "lines", 0, 0, note="no kcov"),
        ]
        rc, out, _ = self._run_main(["--baseline", ""], results)
        self.assertEqual(rc, 1)
        self.assertIn("95.00%", out)
        self.assertIn("99.00%", out)
        self.assertIn("floor", out.lower())

    def test_test_failure_with_and_without_usable_counts_fails_and_reports_separately(
        self,
    ) -> None:
        # Both a measured test failure and an unmeasured export-failed test failure,
        # plus a below-floor result, must all be reported separately.
        results = [
            walker_coverage.Result(
                "rust",
                "lines",
                90,
                100,
                conformance_ok=False,
                conformance_passed=4,
                conformance_failed=1,
            ),
            walker_coverage.Result(
                "cpp",
                "lines",
                0,
                0,
                conformance_ok=False,
                conformance_passed=3,
                conformance_failed=1,
                note="export error: llvm-cov failed",
            ),
            walker_coverage.Result(
                "go",
                "statements",
                9962,
                10000,
                conformance_ok=True,
                conformance_passed=5,
            ),
            walker_coverage.Result("zig", "lines", 0, 0, note="no kcov"),
        ]
        rc, out, _ = self._run_main(
            ["--baseline", "rust=99.64,cpp=100.00,go=99.62,zig=100.00"],
            results,
        )
        self.assertEqual(rc, 1)
        self.assertIn("rust", out)
        self.assertIn("cpp", out)
        self.assertIn("zig", out)
        self.assertIn("99.64", out)


class RunConformanceTests(unittest.TestCase):
    def test_conformance_skip_with_zero_exit_is_treated_as_failure(self) -> None:
        import coverage_common
        from process_safe import ProcessResult

        fake_proc = ProcessResult(0, "  [  go] SKIP  no built binary\n", "")
        with (
            mock.patch.object(coverage_common, "run", return_value=fake_proc),
            captured() as (_, err),
        ):
            ok, passed, failed = coverage_common.run_conformance("go", {})
        self.assertFalse(ok)
        self.assertEqual(passed, 0)
        self.assertGreaterEqual(failed, 1)
        self.assertIn("SKIP", err.getvalue())


class FetchContentSourceArgumentsTests(unittest.TestCase):
    def test_both_trees_become_cmake_source_dir_flags(self) -> None:
        arguments = walker_coverage.fetchcontent_source_arguments(
            {"WALKER_ZSTD_SOURCE_DIR": "/z", "WALKER_SIMDJSON_SOURCE_DIR": "/s"}
        )
        self.assertEqual(
            arguments,
            [
                "-DFETCHCONTENT_SOURCE_DIR_ZSTD=/z",
                "-DFETCHCONTENT_SOURCE_DIR_SIMDJSON=/s",
            ],
        )

    def test_unset_or_empty_variables_clear_stale_cmake_overrides(self) -> None:
        configured = walker_coverage.fetchcontent_source_arguments(
            {"WALKER_ZSTD_SOURCE_DIR": "/z", "WALKER_SIMDJSON_SOURCE_DIR": "/s"}
        )
        self.assertEqual(len(configured), 2)
        self.assertEqual(
            walker_coverage.fetchcontent_source_arguments({}),
            ["-DFETCHCONTENT_SOURCE_DIR_ZSTD=", "-DFETCHCONTENT_SOURCE_DIR_SIMDJSON="],
        )
        self.assertEqual(
            walker_coverage.fetchcontent_source_arguments(
                {"WALKER_ZSTD_SOURCE_DIR": ""}
            ),
            ["-DFETCHCONTENT_SOURCE_DIR_ZSTD=", "-DFETCHCONTENT_SOURCE_DIR_SIMDJSON="],
        )


class VendoredSourcePatternTests(unittest.TestCase):
    def test_provisioned_trees_are_excluded_beside_downloaded_dependencies(
        self,
    ) -> None:
        import re

        pattern = re.compile(
            walker_coverage.vendored_source_pattern(
                {
                    "WALKER_ZSTD_SOURCE_DIR": "/opt/fleet/zstd-source-1.5.7",
                    "WALKER_SIMDJSON_SOURCE_DIR": "/opt/fleet/simdjson-source-4.6.4/",
                }
            )
        )
        self.assertTrue(
            pattern.search("/opt/fleet/zstd-source-1.5.7/lib/common/entropy_common.c")
        )
        self.assertTrue(
            pattern.search("/opt/fleet/simdjson-source-4.6.4/src/simdjson.cpp")
        )
        self.assertTrue(
            pattern.search("/workspace/cpp/build/_deps/zstd-src/lib/zstd.h")
        )
        self.assertFalse(pattern.search("/workspace/cpp/src/main.cpp"))
        self.assertFalse(pattern.search("/opt/fleet/zstd-source-1x5x7/lib/zstd.h"))

    def test_without_provisioned_trees_only_downloaded_dependencies_match(self) -> None:
        self.assertEqual(walker_coverage.vendored_source_pattern({}), "_deps/")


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


class CppCollectorPlatformTests(unittest.TestCase):
    def test_windows_is_reported_unsupported_before_any_build(self) -> None:
        # The Visual Studio generator builds with MSVC, which ignores the clang
        # coverage flags; the collector must say so instead of building and
        # then failing to launch a POSIX-named binary.
        import coverage_cpp

        def no_commands(*_arguments: object, **_keywords: object) -> None:
            raise AssertionError("cov_cpp ran a command on Windows")

        with (
            tempfile.TemporaryDirectory() as scratch,
            mock.patch.multiple(
                coverage_cpp,
                CPP_DIR=Path(scratch),
                have=lambda _tool: True,
                run=no_commands,
                run_conformance=no_commands,
            ),
            mock.patch.object(
                # Only this module's view of sys; create=True keeps the patch
                # applicable to a collector that never consulted the platform.
                coverage_cpp,
                "sys",
                types.SimpleNamespace(platform="win32"),
                create=True,
            ),
        ):
            result = coverage_cpp.cov_cpp()
            self.assertEqual(list(Path(scratch).iterdir()), [])
        self.assertEqual(result.lang, "cpp")
        self.assertEqual(result.total, 0)
        self.assertIn("Windows", result.note)


class CoverageReportTests(unittest.TestCase):
    def _render(self, results: list[walker_coverage.Result]) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "TEST-REPORT.md"
            summary = root / "summary.json"
            with (
                mock.patch.multiple(
                    coverage_report,
                    REPORT=report,
                    SUMMARY=summary,
                    git_describe=lambda: ("deadbee", "main"),
                ),
                captured(),
            ):
                coverage_report.write_report(results)
            return report.read_text()

    def test_collection_error_only_reports_fail_not_pass(self) -> None:
        text = self._render(
            [
                walker_coverage.Result(
                    "go", "lines", 0, 0, note="collection error: build failed"
                )
            ]
        )
        self.assertNotIn("Conformance:  PASS", text)
        self.assertIn(
            "Conformance:  FAIL (0 checks executed; collection error: go)", text
        )
        self.assertIn("collection error: build failed", text)

    def test_skipped_only_reports_skipped_not_pass(self) -> None:
        note = coverage_cpp.WINDOWS_UNSUPPORTED_NOTE
        text = self._render([walker_coverage.Result("cpp", "lines", 0, 0, note=note)])
        self.assertNotIn("Conformance:  PASS", text)
        self.assertIn("Conformance:  SKIPPED (0 checks executed; skipped: cpp)", text)
        self.assertIn(note, text)

    def test_mixed_collection_error_and_skipped_reports_fail_with_both(self) -> None:
        text = self._render(
            [
                walker_coverage.Result(
                    "go", "lines", 0, 0, note="collection error: build failed"
                ),
                walker_coverage.Result(
                    "cpp", "lines", 0, 0, note=coverage_cpp.WINDOWS_UNSUPPORTED_NOTE
                ),
            ]
        )
        self.assertNotIn("Conformance:  PASS", text)
        self.assertIn(
            "Conformance:  FAIL (0 checks executed; collection error: go; skipped: cpp)",
            text,
        )

    def test_empty_results_reports_skipped_not_pass(self) -> None:
        text = self._render([])
        self.assertNotIn("Conformance:  PASS", text)
        self.assertIn(
            "Conformance:  SKIPPED (0 checks executed; no collectors ran)", text
        )

    def test_executed_row_with_zero_checks_reports_skipped_not_pass(self) -> None:
        text = self._render(
            [
                walker_coverage.Result(
                    "go",
                    "statements",
                    10,
                    10,
                    conformance_ok=True,
                    conformance_passed=0,
                )
            ]
        )
        self.assertNotIn("Conformance:  PASS", text)
        self.assertIn(
            "Conformance:  SKIPPED (0 checks executed; no checks ran for go)", text
        )

    def test_passing_run_with_nonzero_checks_reports_pass(self) -> None:
        rust = walker_coverage.Result(
            "rust",
            "lines",
            10,
            10,
            [("main.rs", 10, 10)],
            conformance_ok=True,
            conformance_passed=12,
        )
        skipped = walker_coverage.Result(
            "cpp", "lines", 0, 0, note=coverage_cpp.WINDOWS_UNSUPPORTED_NOTE
        )
        for results in ([rust], [rust, skipped]):
            with self.subTest(count=len(results)):
                text = self._render(results)
                self.assertIn(
                    "Conformance:  PASS (12 checks across measured impls)", text
                )

    def test_failing_conformance_run_reports_fail(self) -> None:
        text = self._render(
            [
                walker_coverage.Result(
                    "rust",
                    "lines",
                    10,
                    10,
                    [("main.rs", 10, 10)],
                    conformance_ok=False,
                    conformance_passed=11,
                    conformance_failed=1,
                )
            ]
        )
        self.assertNotIn("Conformance:  PASS", text)
        self.assertIn("Conformance:  FAIL (11 checks across measured impls)", text)

    def test_cli_baseline_exits_nonzero_and_report_marks_collection_error_fail(
        self,
    ) -> None:
        def fake_run_collectors(_names, _work, *, jobs):
            return [
                walker_coverage.Result(
                    "go", "lines", 0, 0, note="collection error: build failed"
                )
            ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "TEST-REPORT.md"
            summary = root / "summary.json"
            with (
                mock.patch.object(
                    walker_coverage,
                    "sys",
                    mock.Mock(argv=["coverage.py", "go", "--baseline", "go=99.62"]),
                ),
                mock.patch.object(walker_coverage, "COVERAGE_DIR", root),
                mock.patch.object(
                    walker_coverage, "run_collectors", fake_run_collectors
                ),
                mock.patch.multiple(
                    coverage_report,
                    REPORT=report,
                    SUMMARY=summary,
                    git_describe=lambda: ("deadbee", "main"),
                ),
                captured(),
            ):
                rc = walker_coverage.main()
            text = report.read_text()
        self.assertEqual(rc, 1)
        self.assertNotIn("Conformance:  PASS", text)
        self.assertIn(
            "Conformance:  FAIL (0 checks executed; collection error: go)", text
        )


if __name__ == "__main__":
    unittest.main()
