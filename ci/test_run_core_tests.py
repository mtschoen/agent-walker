"""Focused unit tests for ci/run_core_tests.py and workflow wiring."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "shared") not in sys.path:
    sys.path.insert(0, str(ROOT / "shared"))

from ci import run_core_tests  # noqa: E402
from process_safe import ProcessResult  # noqa: E402

WORKFLOW = ROOT / ".gitea" / "workflows" / "ci.yml"

SAMPLE_RUST_STDERR = (
    "     Running unittests src/main.rs (target/release/deps/walker-1)\n"
)
SAMPLE_RUST_STDOUT = (
    "running 1 test\n"
    "test core_ok ... ok\n\n"
    "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s\n"
)
SAMPLE_GO_JSON = (
    "\n".join(
        [
            json.dumps({"Action": "run", "Package": "walker", "Test": "TestCore"}),
            json.dumps(
                {
                    "Action": "pass",
                    "Package": "walker",
                    "Test": "TestCore",
                    "Elapsed": 0.01,
                }
            ),
        ]
    )
    + "\n"
)
SAMPLE_CPP_STDERR = "test-start: core_case\ntest-time: core_case 0.005\n"


def _touch_executable(path: Path, *, executable: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        mode = 0o755 if executable else 0o644
        path.chmod(mode)
    return path


def _populate_binaries(
    repo: Path,
    languages: tuple[str, ...],
    *,
    is_windows: bool,
    cpp_multiconfig: bool = True,
) -> None:
    suffix = ".exe" if is_windows else ""
    if "rust" in languages:
        _touch_executable(repo / "rust" / "target" / "release" / f"walker{suffix}")
    if "go" in languages:
        _touch_executable(repo / "go" / f"walker{suffix}")
    if "zig" in languages:
        _touch_executable(repo / "zig" / "zig-out" / "bin" / f"walker{suffix}")
    if "cpp" in languages:
        cpp_dir = (
            repo / "cpp" / "build" / "Release"
            if (is_windows and cpp_multiconfig)
            else repo / "cpp" / "build"
        )
        _touch_executable(cpp_dir / f"walker{suffix}")
        _touch_executable(cpp_dir / f"walker_unit_tests{suffix}")


class FakeRunner:
    def __init__(self, handler=None) -> None:
        self.calls: list[tuple[list[str], str | None, dict[str, str]]] = []
        self._handler = handler

    def __call__(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        **_kwargs: object,
    ) -> ProcessResult:
        env_copy = dict(env or {})
        self.calls.append((list(command), cwd, env_copy))
        if self._handler is not None:
            result = self._handler(command, cwd, env_copy)
            if result is not None:
                return result
        if command[:2] == ["cargo", "test"]:
            return ProcessResult(0, SAMPLE_RUST_STDOUT, SAMPLE_RUST_STDERR)
        if command[:2] == ["go", "test"]:
            return ProcessResult(0, SAMPLE_GO_JSON, "")
        if command and "walker_unit_tests" in Path(command[0]).name:
            return ProcessResult(0, "", SAMPLE_CPP_STDERR)
        return ProcessResult(0, "ok\n", "")


class SelectionTests(unittest.TestCase):
    def test_none_selected_exits_zero_with_zero_subprocesses(self) -> None:
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmp:
            code = run_core_tests.main(
                [],
                repo_root=Path(tmp),
                environ={
                    "RUN_RUST": "false",
                    "RUN_CPP": "false",
                    "RUN_GO": "false",
                    "RUN_ZIG": "false",
                    "RUN_ANY": "false",
                },
                is_windows=False,
                runner=runner,
            )
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])

    def test_inconsistent_selection_exits_two_with_zero_subprocesses(self) -> None:
        for env in (
            {
                "RUN_RUST": "false",
                "RUN_CPP": "false",
                "RUN_GO": "false",
                "RUN_ZIG": "false",
                "RUN_ANY": "true",
            },
            {
                "RUN_RUST": "true",
                "RUN_CPP": "false",
                "RUN_GO": "false",
                "RUN_ZIG": "false",
                "RUN_ANY": "false",
            },
            {"RUN_RUST": "maybe", "RUN_ANY": "true"},
        ):
            with self.subTest(env=env):
                runner = FakeRunner()
                with tempfile.TemporaryDirectory() as tmp:
                    code = run_core_tests.main(
                        [],
                        repo_root=Path(tmp),
                        environ=env,
                        is_windows=False,
                        runner=runner,
                    )
                self.assertEqual(code, 2)
                self.assertEqual(runner.calls, [])

    def test_single_language_selection_runs_only_selected_language(self) -> None:
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _populate_binaries(repo, ("go",), is_windows=False)
            code = run_core_tests.main(
                ["--go", "true", "--any", "true", "--suite", "core"],
                repo_root=repo,
                environ={},
                is_windows=False,
                runner=runner,
            )
        self.assertEqual(code, 0)
        commands = [cmd for cmd, _cwd, _env in runner.calls]
        self.assertEqual(commands[0], ["go", "build", "-o", "walker", "."])
        self.assertIn("-m", commands[1])
        self.assertIn("not os_specific", commands[1])
        self.assertEqual(
            commands[2], ["go", "test", "-count=1", "-skip", "^TestOSSpecific", "./..."]
        )
        self.assertEqual(
            commands[3][1:],
            [str(repo / "shared" / "conformance.py"), "go", "--suite", "portable"],
        )
        self.assertEqual(len(commands), 4)


class SuiteAndJunitTests(unittest.TestCase):
    def test_all_languages_core_and_junit_generation(self) -> None:
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            junit_dir = Path(tmp) / "junit"
            _populate_binaries(repo, run_core_tests.LANGUAGES, is_windows=False)
            env = {
                "RUN_RUST": "true",
                "RUN_CPP": "true",
                "RUN_GO": "true",
                "RUN_ZIG": "true",
                "RUN_ANY": "true",
                "WALKER_ZSTD_SOURCE_DIR": "/opt/fleet/zstd",
                "WALKER_SIMDJSON_SOURCE_DIR": "/opt/fleet/simdjson",
            }
            code = run_core_tests.main(
                ["--suite", "core", "--junit-dir", str(junit_dir)],
                repo_root=repo,
                environ=env,
                is_windows=False,
                runner=runner,
            )
            self.assertEqual(code, 0)
            commands = [cmd for cmd, _cwd, _env in runner.calls]
            self.assertIn(
                ["cargo", "build", "--release", "--locked", "--all-targets"], commands
            )
            cmake_cfg = next(cmd for cmd in commands if cmd[:2] == ["cmake", "-S"])
            self.assertIn("-DWALKER_BUILD_TESTS=ON", cmake_cfg)
            self.assertIn("-DFETCHCONTENT_SOURCE_DIR_ZSTD=/opt/fleet/zstd", cmake_cfg)
            self.assertIn(
                "-DFETCHCONTENT_SOURCE_DIR_SIMDJSON=/opt/fleet/simdjson", cmake_cfg
            )
            self.assertIn(
                [
                    "cargo",
                    "test",
                    "--release",
                    "--locked",
                    "--no-fail-fast",
                    "--",
                    "--skip",
                    "os_specific_",
                ],
                commands,
            )
            self.assertIn(
                [
                    "go",
                    "test",
                    "-count=1",
                    "-json",
                    "-skip",
                    "^TestOSSpecific",
                    "./...",
                ],
                commands,
            )
            self.assertIn(
                [str(repo / "cpp" / "build" / "walker_unit_tests"), "--core"], commands
            )
            self.assertIn(
                ["zig", "test", "src/main.zig", "--test-filter", "core:"], commands
            )
            for lang in ("rust", "cpp", "go"):
                xml_path = junit_dir / f"unit-{lang}.junit.xml"
                self.assertTrue(xml_path.is_file(), xml_path)
                tree = ElementTree.parse(xml_path)
                self.assertGreaterEqual(len(tree.findall(".//testcase")), 1)
            for lang in run_core_tests.LANGUAGES:
                conf_cmd = next(
                    cmd
                    for cmd in commands
                    if len(cmd) >= 3
                    and cmd[1].endswith("conformance.py")
                    and cmd[2] == lang
                )
                self.assertIn("--junit-xml", conf_cmd)
                self.assertEqual(conf_cmd[3:5], ["--suite", "portable"])
                self.assertIn(
                    str(junit_dir / f"conformance-{lang}.junit.xml"), conf_cmd
                )

    def test_full_suite_omits_core_filters(self) -> None:
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _populate_binaries(repo, run_core_tests.LANGUAGES, is_windows=False)
            code = run_core_tests.main(
                [
                    "--rust",
                    "true",
                    "--cpp",
                    "true",
                    "--go",
                    "true",
                    "--zig",
                    "true",
                    "--any",
                    "true",
                    "--suite",
                    "full",
                ],
                repo_root=repo,
                environ={},
                is_windows=False,
                runner=runner,
            )
        self.assertEqual(code, 0)
        commands = [cmd for cmd, _cwd, _env in runner.calls]
        pytest_cmd = next(cmd for cmd in commands if "pytest" in cmd)
        self.assertNotIn("not os_specific", pytest_cmd)
        self.assertIn(
            ["cargo", "test", "--release", "--locked", "--no-fail-fast"], commands
        )
        self.assertIn(["go", "test", "-count=1", "./..."], commands)
        self.assertIn([str(repo / "cpp" / "build" / "walker_unit_tests")], commands)
        self.assertIn(["zig", "test", "src/main.zig"], commands)
        for cmd in commands:
            if len(cmd) >= 3 and cmd[1].endswith("conformance.py"):
                self.assertNotIn("--suite", cmd)

    def test_satellite_runs_only_platform_checks(self) -> None:
        for is_windows in (False, True):
            with (
                self.subTest(is_windows=is_windows),
                tempfile.TemporaryDirectory() as tmp,
            ):
                repo = Path(tmp) / "repo"
                junit_dir = Path(tmp) / "junit"
                _populate_binaries(
                    repo, run_core_tests.LANGUAGES, is_windows=is_windows
                )
                runner = FakeRunner()
                env = {
                    f"RUN_{lang.upper()}": "true" for lang in run_core_tests.LANGUAGES
                }
                code = run_core_tests.main(
                    ["--suite", "os-specific", "--junit-dir", str(junit_dir)],
                    repo_root=repo,
                    environ={**env, "RUN_ANY": "true"},
                    is_windows=is_windows,
                    runner=runner,
                )
                self.assertEqual(code, 0)
                commands = [cmd for cmd, _cwd, _env in runner.calls]
                pytest_cmd = next(cmd for cmd in commands if "pytest" in cmd)
                self.assertEqual(
                    pytest_cmd[1:6],
                    ["-m", "pytest", "--strict-markers", "-m", "os_specific"],
                )
                cargo = ["cargo", "test", "--release", "--locked", "--no-fail-fast"]
                self.assertIn([*cargo, "os_specific_"], commands)
                go = ["go", "test", "-count=1", "-json"]
                self.assertIn([*go, "-run", "^TestOSSpecific", "./..."], commands)
                cpp_dir = repo / "cpp" / "build"
                cpp_test = (
                    cpp_dir / "Release" / "walker_unit_tests.exe"
                    if is_windows
                    else cpp_dir / "walker_unit_tests"
                )
                self.assertIn([str(cpp_test), "--os-specific"], commands)
                self.assertIn(
                    ["zig", "test", "src/main.zig", "--test-filter", "os_specific:"],
                    commands,
                )
                harness = str(repo / "shared" / "conformance.py")
                for lang in run_core_tests.LANGUAGES:
                    xml = str(junit_dir / f"conformance-{lang}.junit.xml")
                    args = [lang, "--suite", "platform", "--junit-xml", xml]
                    self.assertIn([sys.executable, harness, *args], commands)

    def test_satellite_exposes_successful_test_output(self) -> None:
        def report_zig_case(command, _cwd, _env):
            if command[:2] == ["zig", "test"]:
                return ProcessResult(
                    0, "", "1/2 main.test.os_specific:windows: widePath...OK\n"
                )
            return None

        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(output):
            repo = Path(tmp)
            _populate_binaries(repo, ("zig",), is_windows=True)
            code = run_core_tests.main(
                ["--zig", "true", "--any", "true", "--suite", "os-specific"],
                repo_root=repo,
                environ={},
                is_windows=True,
                runner=FakeRunner(handler=report_zig_case),
            )
        self.assertEqual(code, 0)
        self.assertIn("os_specific:windows: widePath...OK", output.getvalue())


class PlatformResolutionTests(unittest.TestCase):
    def test_windows_multiconfig_and_build_env_file_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _populate_binaries(
                repo, ("rust", "cpp", "zig"), is_windows=True, cpp_multiconfig=True
            )
            expected_cargo_target = str(repo / "cache" / "cargo-target")
            expected_zig_cache = str(repo / "cache" / "zig-cache")

            def handler(command, _cwd, env):
                if command and command[0] == "pwsh":
                    env_file = Path(env["WALKER_BUILD_ENV_FILE"])
                    env_file.write_text(
                        f"CARGO_TARGET_DIR={expected_cargo_target}\n"
                        f"ZIG_LOCAL_CACHE_DIR={expected_zig_cache}\n",
                        encoding="utf-8-sig",
                    )
                    return ProcessResult(0, "built\n", "")
                return None

            runner = FakeRunner(handler=handler)
            code = run_core_tests.main(
                ["--rust", "true", "--cpp", "true", "--zig", "true", "--any", "true"],
                repo_root=repo,
                environ={},
                is_windows=True,
                runner=runner,
            )
            self.assertEqual(code, 0)
            cargo_call = next(
                (cmd, env)
                for cmd, _cwd, env in runner.calls
                if cmd[:2] == ["cargo", "test"]
            )
            zig_call = next(
                (cmd, env)
                for cmd, _cwd, env in runner.calls
                if cmd[:2] == ["zig", "test"]
            )
            cpp_conf = next(
                env
                for cmd, _cwd, env in runner.calls
                if len(cmd) >= 3
                and cmd[1].endswith("conformance.py")
                and cmd[2] == "cpp"
            )
            self.assertEqual(cargo_call[1]["CARGO_TARGET_DIR"], expected_cargo_target)
            self.assertEqual(zig_call[1]["ZIG_LOCAL_CACHE_DIR"], expected_zig_cache)
            self.assertEqual(
                cpp_conf["WALKER_BIN_CPP"],
                str(repo / "cpp" / "build" / "Release" / "walker.exe"),
            )

    def test_windows_single_config_fallback_and_walker_bin_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _populate_binaries(repo, ("cpp",), is_windows=True, cpp_multiconfig=False)
            custom_go = _touch_executable(repo / "custom" / "my-walker.exe")
            runner = FakeRunner()
            code = run_core_tests.main(
                ["--cpp", "true", "--go", "true", "--any", "true"],
                repo_root=repo,
                environ={"WALKER_BIN_GO": str(custom_go)},
                is_windows=True,
                runner=runner,
            )
            self.assertEqual(code, 0)
            cpp_conf = next(
                env
                for cmd, _cwd, env in runner.calls
                if len(cmd) >= 3
                and cmd[1].endswith("conformance.py")
                and cmd[2] == "cpp"
            )
            go_conf = next(
                env
                for cmd, _cwd, env in runner.calls
                if len(cmd) >= 3
                and cmd[1].endswith("conformance.py")
                and cmd[2] == "go"
            )
            self.assertEqual(
                cpp_conf["WALKER_BIN_CPP"], str(repo / "cpp" / "build" / "walker.exe")
            )
            self.assertEqual(go_conf["WALKER_BIN_GO"], str(custom_go))

    def test_normalize_runtime_env_canonicalizes_temp_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp).resolve()
            env = run_core_tests.normalize_runtime_env(
                {"TMPDIR": str(real_dir), "TEMP": str(real_dir), "TMP": str(real_dir)},
                junit_dir=None,
                is_windows=True,
            )
            for key in ("TMPDIR", "TEMP", "TMP"):
                self.assertEqual(env[key], os.path.realpath(str(real_dir)))

    @unittest.skipIf(os.name == "nt", "POSIX executable bit check")
    def test_posix_rejects_non_executable_binary_before_conformance(self) -> None:
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            binary = _touch_executable(repo / "go" / "walker", executable=False)
            self.assertFalse(binary.stat().st_mode & stat.S_IXUSR)
            code = run_core_tests.main(
                ["--go", "true", "--any", "true"],
                repo_root=repo,
                environ={},
                is_windows=False,
                runner=runner,
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(runner.calls), 1)  # only go build ran; no conformance


class FailureModeTests(unittest.TestCase):
    def test_missing_binary_fails_hard_before_conformance(self) -> None:
        for is_windows in (False, True):
            with (
                self.subTest(is_windows=is_windows),
                tempfile.TemporaryDirectory() as tmp,
            ):
                runner = FakeRunner()
                code = run_core_tests.main(
                    ["--rust", "true", "--any", "true", "--suite", "os-specific"],
                    repo_root=Path(tmp),
                    environ={},
                    is_windows=is_windows,
                    runner=runner,
                )
                self.assertEqual(code, 1)
                self.assertEqual(len(runner.calls), 1)

    def test_build_failure_stops_before_tests(self) -> None:
        def fail_build(command, _cwd, _env):
            if command[:2] == ["go", "build"]:
                return ProcessResult(1, "", "compile error\n")
            return None

        runner = FakeRunner(handler=fail_build)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _populate_binaries(repo, ("go",), is_windows=False)
            code = run_core_tests.main(
                ["--go", "true", "--any", "true"],
                repo_root=repo,
                environ={},
                is_windows=False,
                runner=runner,
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(runner.calls), 1)

    def test_unit_test_failure_still_writes_junit_and_exits_nonzero(self) -> None:
        def fail_go_test(command, _cwd, _env):
            if command[:2] == ["go", "test"]:
                failing_json = "\n".join(
                    [
                        json.dumps(
                            {"Action": "run", "Package": "walker", "Test": "TestBroken"}
                        ),
                        json.dumps(
                            {
                                "Action": "fail",
                                "Package": "walker",
                                "Test": "TestBroken",
                                "Elapsed": 0.02,
                            }
                        ),
                    ]
                )
                return ProcessResult(1, failing_json + "\n", "")
            return None

        runner = FakeRunner(handler=fail_go_test)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            junit_dir = Path(tmp) / "junit"
            _populate_binaries(repo, ("go",), is_windows=False)
            code = run_core_tests.main(
                ["--go", "true", "--any", "true", "--junit-dir", str(junit_dir)],
                repo_root=repo,
                environ={},
                is_windows=False,
                runner=runner,
            )
            self.assertEqual(code, 1)
            xml_path = junit_dir / "unit-go.junit.xml"
            self.assertTrue(xml_path.is_file())
            tree = ElementTree.parse(xml_path)
            self.assertEqual(len(tree.findall(".//failure")), 1)

    def test_conformance_skip_output_fails_even_with_zero_exit(self) -> None:
        def skip_conformance(command, _cwd, _env):
            if len(command) >= 3 and command[1].endswith("conformance.py"):
                return ProcessResult(0, "  [  go] SKIP  no built binary\n", "")
            return None

        for is_windows in (False, True):
            with (
                self.subTest(is_windows=is_windows),
                tempfile.TemporaryDirectory() as tmp,
            ):
                repo = Path(tmp)
                _populate_binaries(repo, ("go",), is_windows=is_windows)
                code = run_core_tests.main(
                    ["--go", "true", "--any", "true", "--suite", "os-specific"],
                    repo_root=repo,
                    environ={},
                    is_windows=is_windows,
                    runner=FakeRunner(handler=skip_conformance),
                )
                self.assertEqual(code, 1)


class WorkflowWiringTests(unittest.TestCase):
    @staticmethod
    def _job_blocks() -> dict[str, list[str]]:
        jobs: dict[str, list[str]] = {}
        body = WORKFLOW.read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
        for line in body.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if not line.startswith(" "):
                break
            # ci.yml uses two spaces for job IDs and four for their properties.
            if line.startswith("  ") and not line.startswith("   "):
                job_name, colon, value = line.strip().partition(":")
                if not job_name or not colon or value or job_name in jobs:
                    raise AssertionError(f"Invalid workflow job header: {line}")
                jobs[job_name] = []
            else:
                jobs[job_name].append(line)
        return jobs

    @staticmethod
    def _job_properties(block: list[str]) -> dict[str, str]:
        properties = {}
        for line in block:
            if line == "    steps:":
                break
            if line.startswith("    ") and not line.startswith("     "):
                name, _, value = line.strip().partition(":")
                properties[name] = value.strip()
        return properties

    @staticmethod
    def _evaluate_condition(
        condition: str, variables: dict[str, str], selection: str
    ) -> bool:
        # Evaluate only the comparisons used by the core and satellite guards.
        values = {
            f"vars.{name}": variables.get(name, "")
            for name in ("LINUX_CI", "WINDOWS_CI", "MACOS_CI")
        }
        values["needs.detect-changes.outputs.any"] = selection
        comparisons = []
        for term in condition.split("&&"):
            tokens = term.split()
            if len(tokens) != 3:
                raise AssertionError(f"Unsupported job condition: {term!r}")
            left, operator, right = tokens
            if (
                left not in values
                or operator not in ("==", "!=")
                or right not in ("'off'", "'true'")
            ):
                raise AssertionError(f"Unsupported job condition: {term!r}")
            equal = values[left].casefold() == right[1:-1]
            comparisons.append(equal if operator == "==" else not equal)
        return all(comparisons)

    def test_os_switches_are_scoped_to_satellites(self) -> None:
        jobs = self._job_blocks()
        expected_runners = {
            "quality": "ubuntu-latest",
            "detect-changes": "platform-agnostic-light",
            "python-3-9": "ubuntu-latest",
            "test-core": "platform-agnostic",
            "test-linux": "ubuntu-latest",
            "test-windows": "windows-latest",
        }
        selection = "needs.detect-changes.outputs.any == 'true'"
        switches = {"test-linux": "LINUX_CI", "test-windows": "WINDOWS_CI"}
        self.assertEqual(jobs.keys(), expected_runners.keys())
        for job, runner in expected_runners.items():
            with self.subTest(job=job):
                block = jobs[job]
                properties = self._job_properties(block)
                self.assertEqual(properties["runs-on"], runner)
                for switch in {"LINUX_CI", "WINDOWS_CI", "MACOS_CI"} - {switches.get(job)}:
                    self.assertNotIn(switch, "\n".join(block))
                if job in switches:
                    self.assertEqual(
                        properties["if"],
                        f"vars.{switches[job]} != 'off' && {selection}",
                    )
                if job == "test-core":
                    self.assertEqual(properties["if"], selection)
                if job == "detect-changes":
                    self.assertNotIn("if", properties)

    def test_satellite_switches_and_implementation_selection(self) -> None:
        jobs = self._job_blocks()
        conditions = [
            self._job_properties(jobs[job])["if"]
            for job in ("test-core", "test-linux", "test-windows")
        ]
        linux_off = {"LINUX_CI": "off"}
        windows_off = {"WINDOWS_CI": "off"}
        both_off = {**linux_off, **windows_off}
        for variables, selection, expected in (
            ({}, "true", (True, True, True)),
            ({}, "false", (False, False, False)),
            (linux_off, "true", (True, False, True)),
            (linux_off, "false", (False, False, False)),
            (windows_off, "true", (True, True, False)),
            (windows_off, "false", (False, False, False)),
            (both_off, "true", (True, False, False)),
            (both_off, "false", (False, False, False)),
            (
                {"LINUX_CI": "on", "WINDOWS_CI": "on", "MACOS_CI": "off"},
                "true",
                (True, True, True),
            ),
        ):
            with self.subTest(variables=variables, selection=selection):
                self.assertEqual(
                    tuple(
                        self._evaluate_condition(condition, variables, selection)
                        for condition in conditions
                    ),
                    expected,
                )

    def _job_block(self, job_name: str) -> str:
        return "\n".join(self._job_blocks()[job_name])

    def test_test_core_job_is_instrument_free(self) -> None:
        block = self._job_block("test-core")
        self.assertIn("ci/run_core_tests.py --suite core", block)
        self.assertNotIn("shared/coverage.py", block)
        self.assertNotIn("post-coverage-status.py", block)
        self.assertNotIn("kcov", block)
        self.assertNotIn("--baseline", block)

    def test_test_linux_uses_core_runner_for_non_manual_and_gates_coverage(
        self,
    ) -> None:
        block = self._job_block("test-linux")
        self.assertIn("RUN_ANY: ${{ needs.detect-changes.outputs.any }}", block)
        self.assertIn("if: github.event_name != 'workflow_dispatch'", block)
        self.assertIn(
            "python ci/run_core_tests.py --suite os-specific --junit-dir TestResults",
            block,
        )
        cov_step = block.split("- name: Run conformance and coverage gate\n", 1)[
            1
        ].split("\n      - ", 1)[0]
        self.assertIn("if: github.event_name == 'workflow_dispatch'", cov_step)
        post_step = block.split("- name: Post coverage status\n", 1)[1]
        self.assertIn(
            "if: always() && github.event_name == 'workflow_dispatch'", post_step
        )
        self.assertIn("shared/coverage.py", cov_step)
        self.assertIn("ci/post-coverage-status.py", post_step)

    def test_test_windows_runs_satellite_instead_of_provider_replay(self) -> None:
        block = self._job_block("test-windows")
        self.assertIn("RUN_ANY: ${{ needs.detect-changes.outputs.any }}", block)
        self.assertIn("name: Probe provisioned Go", block)
        self.assertIn("ci/run_core_tests.py --suite os-specific", block)
        self.assertNotIn("search/test_opencode_search.py", block)
        self.assertNotIn("search/test_session_search.py", block)

    def test_python_compatibility_replay_is_reserved_for_full_runs(self) -> None:
        block = self._job_block("python-3-9")
        self.assertIn(
            "if: github.server_url != 'https://github.com' && github.event_name != 'pull_request'",
            block,
        )
        self.assertIn("python -m pytest --strict-markers search ci -q", block)


if __name__ == "__main__":
    unittest.main()
