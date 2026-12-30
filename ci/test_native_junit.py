"""Converters from stock toolchain test output to JUnit XML."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

SHARED_DIRECTORY = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(SHARED_DIRECTORY))

import coverage_common
import coverage_cpp
import coverage_go
import coverage_rust
import native_junit
from native_junit import Case
from process_safe import ProcessResult

GO_OUTPUT = """\
{"Action":"start","Package":"walker"}
{"Action":"run","Package":"walker","Test":"TestPasses"}
{"Action":"output","Package":"walker","Test":"TestPasses","Output":"=== RUN   TestPasses\\n"}
{"Action":"pass","Package":"walker","Test":"TestPasses","Elapsed":0.25}
{"Action":"run","Package":"walker","Test":"TestFails"}
{"Action":"fail","Package":"walker","Test":"TestFails","Elapsed":1.5}
this line is not JSON
[1, 2]
{"Action":"run","Package":"walker","Test":"TestSkips"}
{"Action":"skip","Package":"walker","Test":"TestSkips","Elapsed":0}
{"Action":"run","Package":"walker","Test":"TestHangs"}
{"Action":"output","Package":"walker","Output":"FAIL\\n"}
{"Action":"fail","Package":"walker","Elapsed":2}
{"Action":"fail","Package":"walker/broken","Elapsed":0}
{"Action":"pass","Package":"walker/fine","Elapsed":0.1}
"""

CPP_OUTPUT = """\
test-start: test_passes
  ok: first
test-time: test_passes 0.250000
test-start: test_fails
  ok: before
FAIL: the second expectation
test-time: test_fails 1.500000
test-start: test_skips
  skip: running as root
test-time: test_skips 0.000010
test-time: malformed
test-time: test_unstarted not-a-number
some library warning
test-start: test_crashes
  ok: before the crash
"""

RUST_STDERR = """\
   Compiling walker v0.3.0 (/repo/rust)
    Finished `release` profile [optimized] target(s) in 1.00s
     Running unittests src/main.rs (target/release/deps/walker-0123)
     Running tests/closed_stdout.rs (target\\release\\deps\\closed_stdout-4567.exe)
     Running tests/aborts.rs (target/release/deps/aborts-89ab)
"""

RUST_STDOUT = """\

running 3 tests
test usage::tests::passes ... ok
test usage::tests::fails - should panic ... FAILED
test usage::tests::skipped ... ignored, needs a network
test garbled line

failures:

---- usage::tests::fails stdout ----
test printed_by_the_failing_test ... ok

failures:
    usage::tests::fails

test result: FAILED. 1 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out; finished in 1.25s


running 1 test
test closed_reader ... ok

test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.50s


running 1 test
"""


class GoTests(unittest.TestCase):
    def test_each_test_has_its_elapsed_time_and_outcome(self) -> None:
        classname = "unit.go.walker"
        self.assertEqual(
            native_junit.go_cases(GO_OUTPUT),
            [
                Case(classname, "TestPasses", 0.25, "passed"),
                Case(classname, "TestFails", 1.5, "failed"),
                Case(classname, "TestSkips", 0.0, "skipped"),
                Case(classname, "TestHangs", None, "error"),
                Case("unit.go.walker/broken", "(package)", 0.0, "error"),
            ],
        )

    def test_skip_reason_is_preserved_for_go_skips(self) -> None:
        go_skip_json = (
            '{"Action":"run","Package":"walker","Test":"TestOSSpecificLocked"}\n'
            '{"Action":"output","Package":"walker","Test":"TestOSSpecificLocked",'
            '"Output":"=== RUN   TestOSSpecificLocked\\n"}\n'
            '{"Action":"output","Package":"walker","Test":"TestOSSpecificLocked",'
            '"Output":"    beacons_test.go:320: chmod 000 ineffective for root\\n"}\n'
            '{"Action":"output","Package":"walker","Test":"TestOSSpecificLocked",'
            '"Output":"--- SKIP: TestOSSpecificLocked (0.00s)\\n"}\n'
            '{"Action":"skip","Package":"walker","Test":"TestOSSpecificLocked","Elapsed":0.0}\n'
        )
        self.assertEqual(
            native_junit.go_cases(go_skip_json),
            [
                Case(
                    "unit.go.walker",
                    "TestOSSpecificLocked",
                    0.0,
                    "skipped",
                    "beacons_test.go:320: chmod 000 ineffective for root",
                )
            ],
        )

    def test_output_text_is_rebuilt_for_the_failure_log(self) -> None:
        self.assertEqual(
            native_junit.go_output_text(GO_OUTPUT),
            "=== RUN   TestPasses\nthis line is not JSON\n[1, 2]\nFAIL\n",
        )


class CppTests(unittest.TestCase):
    def test_runner_lines_become_cases(self) -> None:
        classname = "unit.cpp"
        self.assertEqual(
            native_junit.cpp_cases(CPP_OUTPUT),
            [
                Case(classname, "test_passes", 0.25, "passed"),
                Case(
                    classname,
                    "test_fails",
                    1.5,
                    "failed",
                    "the second expectation",
                ),
                Case(classname, "test_skips", 0.00001, "skipped", "running as root"),
                Case(classname, "test_crashes", None, "error"),
            ],
        )


class RustTests(unittest.TestCase):
    def test_binaries_carry_the_time_and_tests_only_their_outcome(self) -> None:
        unit = "unit.rust.src/main.rs"
        integration = "unit.rust.tests/closed_stdout.rs"
        self.assertEqual(
            native_junit.rust_cases(RUST_STDOUT, RUST_STDERR),
            [
                Case(
                    unit,
                    "(whole test binary)",
                    1.25,
                    "failed",
                    "usage::tests::fails",
                    "usage::tests::passes: passed\n"
                    "usage::tests::fails: failed\n"
                    "usage::tests::skipped: skipped",
                ),
                Case(unit, "usage::tests::fails", None, "failed"),
                Case(unit, "usage::tests::skipped", None, "skipped"),
                Case(
                    integration,
                    "(whole test binary)",
                    0.5,
                    "passed",
                    "",
                    "closed_reader: passed",
                ),
                Case("unit.rust.tests/aborts.rs", "(whole test binary)", None, "error"),
            ],
        )


class WriteTests(unittest.TestCase):
    def test_file_name_and_elements(self) -> None:
        cases = [
            Case("unit.go.walker", "TestPasses", 0.25, "passed"),
            Case("unit.go.walker", "TestFails", 1.5, "failed", "why"),
            Case("unit.go.walker", "TestSkips", 0.0, "skipped", "running as root"),
            Case("unit.go.walker", "TestHangs", None, "error", output="a\nb"),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            environment = {coverage_common.JUNIT_DIRECTORY_ENV: temporary}
            native_junit.write_report(environment, "go", cases)
            root = ElementTree.parse(Path(temporary) / "unit-go.junit.xml").getroot()
        found = [
            (case.get("name"), case.get("time"), [child.tag for child in case])
            for case in root.iter("testcase")
        ]
        self.assertEqual(
            found,
            [
                ("TestPasses", "0.250", []),
                ("TestFails", "1.500", ["failure"]),
                ("TestSkips", "0.000", ["skipped"]),
                ("TestHangs", None, ["error", "system-out"]),
            ],
        )
        self.assertEqual(root.find(".//failure").get("message"), "why")
        self.assertEqual(root.find(".//skipped").get("message"), "running as root")

    def test_summarize_cases_and_disallowed_go_skips(self) -> None:
        cases = [
            Case("unit.go.walker", "TestPasses", 0.1, "passed"),
            Case("unit.go.walker", "TestOSSpecificPerm", 0.0, "skipped", "root"),
            Case("unit.go.walker", "TestOther", 0.0, "skipped", "optional"),
            Case("unit.go.walker", "TestFails", 0.2, "failed", "boom"),
        ]
        summary = native_junit.summarize_cases(cases)
        self.assertEqual((summary.passed, summary.skipped, summary.failed), (1, 2, 1))
        self.assertEqual(
            summary.format_line("unit:go"),
            "[unit:go] 1 passed, 2 skipped, 1 failed (skipped: TestOSSpecificPerm, TestOther)",
        )
        self.assertEqual(
            [
                c.name
                for c in native_junit.disallowed_go_skips(cases, suite="os-specific")
            ],
            ["TestOSSpecificPerm", "TestOther"],
        )
        self.assertEqual(
            [c.name for c in native_junit.disallowed_go_skips(cases, suite="full")],
            ["TestOSSpecificPerm"],
        )
        self.assertEqual(
            native_junit.disallowed_go_skips(cases, suite="core"),
            [],
        )

    def test_nothing_is_written_without_the_flag(self) -> None:
        with patch.object(Path, "mkdir", side_effect=AssertionError("wrote")):
            native_junit.write_report({}, "go", [])


class CollectorTests(unittest.TestCase):
    """Each collector turns its one coverage test run into a unit report."""

    def collect(self, module, directory_name, collector, native_result):
        commands: list[list[str]] = []

        def runner(command, **_keywords):
            command = [str(part) for part in command]
            commands.append(command)
            if command[1:2] == ["test"] or command[0].endswith("walker_unit_tests"):
                return native_result
            return ProcessResult(0, '{"data": [{}]}', "")

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for name in ("go.mod", "Cargo.toml", "go-cov.txt"):
                (directory / name).write_text("", encoding="utf-8")
            results = directory / "results"
            variable = coverage_common.JUNIT_DIRECTORY_ENV
            with (
                patch.dict(os.environ, {variable: str(results)}),
                patch.object(module, directory_name, directory),
                patch.object(module, "run", runner),
                patch.object(module, "have", return_value=True),
                patch.object(module, "run_conformance", return_value=(True, 1, 0)),
                patch.object(module, "say"),
                patch.object(os, "geteuid", return_value=1000, create=True),
                patch.object(sys, "platform", "linux"),
            ):
                getattr(module, collector)()
            names = [
                case.get("name")
                for report in results.glob("unit-*.junit.xml")
                for case in ElementTree.parse(report).getroot().iter("testcase")
            ]
        return names, commands

    def test_go(self) -> None:
        output = ProcessResult(0, GO_OUTPUT, "")
        names, commands = self.collect(coverage_go, "GO_DIR", "cov_go", output)
        self.assertIn("TestPasses", names)
        tests = [command for command in commands if command[1:2] == ["test"]]
        self.assertEqual(len(tests), 1)
        self.assertLess(tests[0].index("-json"), tests[0].index("-args"))

    def test_go_without_the_flag_keeps_the_plain_command(self) -> None:
        with patch.dict(os.environ):
            os.environ.pop(coverage_common.JUNIT_DIRECTORY_ENV, None)
            self.assertEqual(coverage_go.json_flags(dict(os.environ)), [])

    def test_cpp(self) -> None:
        output = ProcessResult(0, "", CPP_OUTPUT)
        names, _ = self.collect(coverage_cpp, "CPP_DIR", "cov_cpp", output)
        self.assertIn("test_passes", names)

    def test_go_root_posix_uses_unprivileged_exec_and_rejects_skips(self) -> None:
        calls: list[tuple[list[str], dict[str, str]]] = []
        skip_json = (
            '{"Action":"run","Package":"walker","Test":"TestOSSpecificLocked"}\n'
            '{"Action":"output","Package":"walker","Test":"TestOSSpecificLocked",'
            '"Output":"    beacons_test.go:320: chmod 000 ineffective for root\\n"}\n'
            '{"Action":"skip","Package":"walker","Test":"TestOSSpecificLocked","Elapsed":0.0}\n'
        )
        stage_exists_during_textfmt = False

        def runner(command, **kwargs):
            nonlocal stage_exists_during_textfmt
            cmd = [str(part) for part in command]
            env = dict(kwargs.get("env") or {})
            calls.append((cmd, env))
            if cmd[:2] == ["go", "test"]:
                return ProcessResult(0, skip_json, "")
            if cmd[:3] == ["go", "tool", "covdata"]:
                stage_exists_during_textfmt = True
                return ProcessResult(0, "", "")
            return ProcessResult(0, "", "")

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "go.mod").write_text("", encoding="utf-8")
            (directory / "go-cov.txt").write_text("mode: set\n", encoding="utf-8")
            results = directory / "results"
            with (
                patch.dict(
                    os.environ, {coverage_common.JUNIT_DIRECTORY_ENV: str(results)}
                ),
                patch.object(coverage_go, "GO_DIR", directory),
                patch.object(coverage_go, "run", runner),
                patch.object(coverage_go, "have", return_value=True),
                patch.object(coverage_go, "run_conformance", return_value=(True, 1, 0)),
                patch.object(coverage_go, "say"),
                patch.object(coverage_go, "warn"),
                patch.object(coverage_go, "should_drop_privileges", return_value=True),
                patch.object(os, "chown", create=True),
                patch.object(sys, "platform", "linux"),
            ):
                result = coverage_go.cov_go()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertFalse(result.unit_ok)
        self.assertFalse(result.conformance_ok)
        self.assertTrue(stage_exists_during_textfmt)
        go_test_cmd, go_test_env = next(
            (cmd, env) for cmd, env in calls if cmd[:2] == ["go", "test"]
        )
        self.assertIn("-exec", go_test_cmd)
        self.assertIn(
            "--exec-unprivileged", go_test_cmd[go_test_cmd.index("-exec") + 1]
        )
        self.assertIn(coverage_common.UNPRIV_STAGE_DIR_ENV, go_test_env)
        stage_dir = go_test_env[coverage_common.UNPRIV_STAGE_DIR_ENV]
        self.assertIn(
            f"-test.gocoverdir={Path(stage_dir) / 'covdata-unit'}", go_test_cmd
        )

    def test_cpp_root_posix_stages_profraw_and_rejects_skips(self) -> None:
        calls: list[tuple[list[str], dict[str, str]]] = []
        copied_profraws: list[str] = []

        def runner(command, **kwargs):
            cmd = [str(part) for part in command]
            env = dict(kwargs.get("env") or {})
            calls.append((cmd, env))
            if "--exec-unprivileged" in cmd:
                profile_tpl = env["LLVM_PROFILE_FILE"]
                Path(profile_tpl.replace("%p", "123")).write_bytes(b"profraw")
                return ProcessResult(0, "", CPP_OUTPUT)
            if cmd[0] == "llvm-profdata":
                copied_profraws.extend(cmd)
                return ProcessResult(0, "", "")
            return ProcessResult(0, '{"data": [{}]}', "")

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with (
                patch.object(coverage_cpp, "CPP_DIR", directory),
                patch.object(coverage_cpp, "run", runner),
                patch.object(coverage_cpp, "have", return_value=True),
                patch.object(
                    coverage_cpp, "run_conformance", return_value=(True, 1, 0)
                ),
                patch.object(coverage_cpp, "say"),
                patch.object(coverage_cpp, "warn"),
                patch.object(coverage_cpp, "should_drop_privileges", return_value=True),
                patch.object(os, "chown", create=True),
                patch.object(sys, "platform", "linux"),
            ):
                result = coverage_cpp.cov_cpp()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertFalse(result.unit_ok)
        self.assertFalse(result.conformance_ok)
        unit_cmd, unit_env = next(
            (cmd, env) for cmd, env in calls if "--exec-unprivileged" in cmd
        )
        self.assertTrue(unit_cmd[-1].endswith("walker_unit_tests"))
        self.assertIn(coverage_common.UNPRIV_STAGE_DIR_ENV, unit_env)
        self.assertTrue(
            any(arg.endswith("cpp-unit-123.profraw") for arg in copied_profraws)
        )

    def test_rust(self) -> None:
        output = ProcessResult(0, RUST_STDOUT, RUST_STDERR)
        # Copied when called, so it includes the directory `collect` sets.
        with patch.object(
            coverage_rust, "_rust_env", side_effect=lambda: dict(os.environ)
        ):
            names, _ = self.collect(coverage_rust, "RUST_DIR", "cov_rust", output)
        self.assertIn(native_junit.WHOLE_BINARY, names)


if __name__ == "__main__":
    unittest.main()
