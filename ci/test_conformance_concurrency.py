from __future__ import annotations

import io
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SHARED_DIRECTORY = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(SHARED_DIRECTORY))

import conformance
import coverage_common
import process_safe
from process_safe import ProcessResult, ProcessTimeout


def printing_check(label: str, outcome: bool):
    def check(*_arguments: object) -> bool:
        print(f"line from {label}")
        return outcome

    check.__name__ = f"check_{label}"
    return check


class ResolveWorkerCountTests(unittest.TestCase):
    def test_sequential_flag_wins(self) -> None:
        self.assertEqual(
            conformance.resolve_worker_count(
                ["--sequential", "--workers", "4"], {conformance.WORKERS_ENV: "6"}
            ),
            1,
        )

    def test_flag_beats_environment(self) -> None:
        self.assertEqual(
            conformance.resolve_worker_count(
                ["rust", "--workers", "3"], {conformance.WORKERS_ENV: "6"}
            ),
            3,
        )

    def test_environment_used_without_flag(self) -> None:
        self.assertEqual(
            conformance.resolve_worker_count([], {conformance.WORKERS_ENV: "5"}), 5
        )

    def test_default_is_bounded_cpu_count(self) -> None:
        count = conformance.resolve_worker_count([], {})
        self.assertGreaterEqual(count, 1)
        self.assertLessEqual(count, conformance.MAXIMUM_DEFAULT_WORKERS)

    def test_rejects_non_positive_and_missing_values(self) -> None:
        with self.assertRaises(ValueError):
            conformance.resolve_worker_count(["--workers", "0"], {})
        with self.assertRaises(ValueError):
            conformance.resolve_worker_count(["--workers"], {})
        with self.assertRaises(ValueError):
            conformance.resolve_worker_count([], {conformance.WORKERS_ENV: "many"})


class SplitArgumentsTests(unittest.TestCase):
    def test_flags_removed_languages_kept_in_order(self) -> None:
        self.assertEqual(
            conformance.split_arguments(
                ["rust", "--workers", "2", "go", "--sequential"]
            ),
            ["rust", "go"],
        )


class SuiteSelectionTests(unittest.TestCase):
    def test_suite_flag_preserves_other_arguments(self) -> None:
        self.assertEqual(conformance.take_suite_flag(["go"]), ("full", ["go"]))
        for suite in ("full", "portable", "platform"):
            with self.subTest(suite=suite):
                self.assertEqual(
                    conformance.take_suite_flag(["go", "--suite", suite, "rust"]),
                    (suite, ["go", "rust"]),
                )

    def test_invalid_suite_flags_are_rejected(self) -> None:
        for flags in (
            ["--suite"],
            ["--suite", "unknown"],
            ["--suite", "portable", "--suite", "platform"],
        ):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                conformance.take_suite_flag(flags)

    def test_portable_and_platform_partition_full_registry(self) -> None:
        checks = conformance.CHECKS
        self.assertEqual(
            {scope for _, _, scope in checks}, {"portable", "platform", "posix"}
        )
        full = conformance.select_checks(checks)
        portable = conformance.select_checks(checks, "portable")
        posix = conformance.select_checks(checks, "platform", os_name="posix")
        windows = conformance.select_checks(checks, "platform", os_name="nt")
        self.assertEqual(len(set(full)), 45)
        self.assertEqual(len(portable), 33)
        self.assertEqual(len(posix), 12)
        self.assertEqual(len(windows), 11)
        self.assertFalse(set(portable) & set(posix))
        self.assertCountEqual(portable + posix, full)
        self.assertCountEqual(
            windows + [(conformance.check_beacons_probe_error_fallback, False)], posix
        )


class RunChecksTests(unittest.TestCase):
    def test_all_tasks_are_submitted_before_results_are_read(self) -> None:
        submitted = []

        class Future:
            def __init__(self, check, arguments):
                self.check = check
                self.arguments = arguments

            def result(self):
                self.assert_all_submitted()
                return self.check(*self.arguments)

            @staticmethod
            def assert_all_submitted():
                if len(submitted) != 2:
                    raise AssertionError("result read before both tasks were submitted")

        class Executor:
            def __init__(self, max_workers):
                self.max_workers = max_workers

            def __enter__(self):
                if self.max_workers != 2:
                    raise AssertionError("worker pool was made serial")
                return self

            def __exit__(self, *_arguments):
                return False

            def submit(self, function, *arguments):
                future = Future(function, arguments)
                submitted.append(future)
                return future

        with patch.object(conformance, "ThreadPoolExecutor", Executor):
            results = conformance.run_checks(
                [
                    (printing_check("first", True), ()),
                    (printing_check("second", False), ()),
                ],
                workers=2,
            )
        self.assertEqual(
            results, [(True, "line from first\n"), (False, "line from second\n")]
        )

    def test_crashing_check_is_a_failure_and_later_checks_run(self) -> None:
        def crashing(*_arguments: object) -> bool:
            raise RuntimeError("boom")

        crashing.__name__ = "check_crashing"
        for workers in (1, 2):
            with self.subTest(workers=workers):
                live_output = io.StringIO()
                with redirect_stdout(live_output):
                    results = conformance.run_checks(
                        [(crashing, ()), (printing_check("next", True), ())],
                        workers=workers,
                    )
                self.assertEqual([passed for passed, _ in results], [False, True])
                if workers == 1:
                    self.assertEqual(results[0][1], "")
                    self.assertIn("check_crashing", live_output.getvalue())
                    self.assertIn("line from next", live_output.getvalue())
                else:
                    self.assertIn("check_crashing", results[0][1])
                    self.assertIn("boom", results[0][1])

    def test_stdout_restored_after_run(self) -> None:
        original = sys.stdout
        conformance.run_checks([(printing_check("a", True), ())], workers=2)
        self.assertIs(sys.stdout, original)

    def test_sequential_prints_skip_before_next_language_check(self) -> None:
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["conformance.py", "--sequential", "rust", "go"]),
            patch.dict(
                conformance.os.environ,
                WALKER_BIN_RUST=str(Path(__file__).with_name("missing-walker")),
                WALKER_BIN_GO=__file__,
            ),
            patch.object(
                conformance,
                "CHECKS",
                ((printing_check("go", True), False, "portable"),),
            ),
            redirect_stdout(output),
            self.assertRaises(SystemExit) as exit_status,
        ):
            conformance.main()
        self.assertEqual(exit_status.exception.code, 0)
        self.assertLess(
            output.getvalue().index("[rust] SKIP"),
            output.getvalue().index("line from go"),
        )


class CoverageConformanceTests(unittest.TestCase):
    def test_failure_log_keeps_first_hang_before_output_tail(self) -> None:
        lines = ["HANG GUARD FAIL: no exit within 300s: ['walker']"]
        lines.extend(f"check {number} OK" for number in range(30))
        result = ProcessResult(1, "\n".join(lines) + "\n", "")
        stderr = io.StringIO()
        with (
            patch.object(coverage_common, "run", return_value=result),
            redirect_stderr(stderr),
        ):
            ok, passed, failed = coverage_common.run_conformance("go", {})
        self.assertFalse(ok)
        self.assertEqual(passed, 30)
        self.assertEqual(failed, 1)
        log = stderr.getvalue()
        self.assertIn(lines[0], log)
        self.assertIn("check 29 OK", log)


class CoverageParentGuardTests(unittest.TestCase):
    def test_parent_guard_timeout_still_emits_partial_diagnostics(self) -> None:
        hang = "HANG GUARD FAIL: no exit within 300s: ['walker']"
        partial = f"check 1 OK\n{hang}\ncheck 2 OK\n"

        def timing_out_runner(command, **keywords):
            raise ProcessTimeout(command, 1800.0, stdout=partial, stderr="tail")

        stderr = io.StringIO()
        with (
            patch.object(coverage_common, "run", timing_out_runner),
            redirect_stderr(stderr),
        ):
            ok, passed, failed = coverage_common.run_conformance("go", {})
        self.assertFalse(ok)
        self.assertEqual(passed, 2)
        log = stderr.getvalue()
        self.assertIn(hang, log)
        self.assertIn("parent guard", log)


class KilledChildOutputTests(unittest.TestCase):
    def test_timeout_carries_output_written_before_the_kill(self) -> None:
        killed = threading.Event()

        class FakeProcess:
            returncode = None

            def communicate(self):
                killed.wait()
                return "partial out", "partial err"

            def kill(self):
                killed.set()

        with patch.object(process_safe.subprocess, "Popen", return_value=FakeProcess()):
            with self.assertRaises(ProcessTimeout) as raised:
                process_safe.run_captured(["walker"], timeout=0.01)
        self.assertEqual(raised.exception.stdout, "partial out")
        self.assertEqual(raised.exception.stderr, "partial err")


class HangGuardTests(unittest.TestCase):
    def test_every_spawn_gets_the_named_guard_and_no_literal_timeout(self) -> None:
        seen = {}

        def fake(command, **keywords):
            seen.update(keywords)
            return ProcessResult(0, "out", "")

        with patch.object(conformance, "run_captured", fake):
            result = conformance.run_walker_process(["walker", "--help"], text=True)
        self.assertEqual(result.stdout, "out")
        self.assertEqual(seen["timeout"], conformance.HANG_GUARD_SECONDS)
        source = Path(conformance.__file__).read_text(encoding="utf-8")
        self.assertNotIn("timeout=10", source)
        self.assertEqual(source.count("timeout="), 1)

    def test_hang_stops_only_its_own_check(self) -> None:
        launched = []

        def launch(command, **keywords):
            launched.append(command)
            if command != ["walker", "next check"]:
                raise ProcessTimeout(command, keywords["timeout"])
            return ProcessResult(0, "", "")

        def hangs(*_arguments: object) -> bool:
            try:
                conformance.run_walker_process(["walker", "first fixture"])
            except Exception:
                print("fixture mismatch")
            conformance.run_walker_process(["walker", "second fixture"])
            return True

        def fine(*_arguments: object) -> bool:
            return (
                conformance.run_walker_process(["walker", "next check"]).returncode == 0
            )

        class FlushTrackingOutput(io.StringIO):
            flushed = False

            def flush(self):
                self.flushed = True
                super().flush()

        for workers in (1, 2):
            with self.subTest(workers=workers):
                launched.clear()
                output = io.StringIO()
                diagnostics = FlushTrackingOutput()
                with (
                    patch.object(conformance, "run_captured", launch),
                    redirect_stdout(output),
                    redirect_stderr(diagnostics),
                ):
                    results = conformance.run_checks([(hangs, ()), (fine, ())], workers)
                self.assertEqual([passed for passed, _ in results], [False, True])
                self.assertCountEqual(
                    launched, [["walker", "first fixture"], ["walker", "next check"]]
                )
                text = output.getvalue() + results[0][1]
                self.assertNotIn("HANG GUARD FAIL", text)
                self.assertEqual(diagnostics.getvalue().count("HANG GUARD FAIL"), 1)
                self.assertIn("['walker', 'first fixture']", diagnostics.getvalue())
                self.assertTrue(diagnostics.flushed)
                self.assertNotIn("fixture mismatch", text)


if __name__ == "__main__":
    unittest.main()
