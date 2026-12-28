from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared.process_safe import run_captured
from ci.test_install_scripts import HANG_GUARD_SECONDS

SCRIPT_PATH = Path(__file__).resolve().parent / "baked-toolchain.sh"


@pytest.mark.os_specific
@unittest.skipUnless(os.name == "posix", "exercises Linux baked-toolchain.sh")
class BakedToolchainTests(unittest.TestCase):
    def run_script(
        self,
        arguments: list[str],
        *,
        image_environment: Path | None = None,
        runner_temp: Path | None = None,
        extra_environment: dict[str, str] | None = None,
    ) -> tuple[int, str, str, str, str]:
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            github_output_path = temporary_path / "github_output"
            github_path_path = temporary_path / "github_path"
            github_output_path.touch()
            github_path_path.touch()
            github_environment_path = temporary_path / "github_env"
            github_environment_path.touch()

            effective_runner_temp = (
                runner_temp
                if runner_temp is not None
                else temporary_path / "runner_temp"
            )
            effective_runner_temp.mkdir(parents=True, exist_ok=True)

            environment = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "GITHUB_OUTPUT": str(github_output_path),
                "GITHUB_PATH": str(github_path_path),
                "GITHUB_ENV": str(github_environment_path),
                "RUNNER_TEMP": str(effective_runner_temp),
                "TMPDIR": str(effective_runner_temp),
            }
            if image_environment is not None:
                environment["FLEET_IMAGE_ENV"] = str(image_environment)
            else:
                environment["FLEET_IMAGE_ENV"] = str(temporary_path / "missing.env")

            if extra_environment:
                environment.update(extra_environment)

            completed_process = run_captured(
                ["bash", str(SCRIPT_PATH), *arguments],
                timeout=HANG_GUARD_SECONDS,
                env=environment,
            )

            output_content = github_output_path.read_text(encoding="utf-8")
            path_content = github_path_path.read_text(encoding="utf-8")
            self.last_environment_content = github_environment_path.read_text(
                encoding="utf-8"
            )

            return (
                completed_process.returncode,
                completed_process.stdout,
                completed_process.stderr,
                output_content,
                path_content,
            )

    def test_requires_arguments(self) -> None:
        returncode, _stdout, stderr, _output_content, _path_content = self.run_script(
            []
        )
        self.assertEqual(returncode, 2)
        self.assertIn("usage: ", stderr)
        self.assertIn("TOOL...", stderr)

    def test_rejects_unknown_toolchain(self) -> None:
        returncode, _stdout, stderr, _output_content, _path_content = self.run_script(
            ["bogus"]
        )
        self.assertEqual(returncode, 2)
        self.assertIn("unknown toolchain: bogus", stderr)

    def test_reports_false_for_go_rust_zig_kcov_outside_fleet_image(self) -> None:
        returncode, _stdout, _stderr, output_content, path_content = self.run_script(
            ["go", "rust", "zig", "kcov"]
        )
        self.assertEqual(returncode, 0)
        self.assertEqual(
            output_content, "go=false\nrust=false\nzig=false\nkcov=false\n"
        )
        self.assertEqual(path_content, "")

    def test_reports_false_outside_fleet_image(self) -> None:
        returncode, _stdout, _stderr, output_content, path_content = self.run_script(
            ["node", "python", "shellcheck"]
        )
        self.assertEqual(returncode, 0)
        self.assertEqual(output_content, "node=false\npython=false\nshellcheck=false\n")
        self.assertEqual(path_content, "")

    def test_detects_baked_node(self) -> None:
        cases = [
            (
                "matching",
                (
                    "FLEET_NODE_VERSION=22.18.0\n"
                    "function /opt/fleet/node-22.18.0/bin/node() {\n"
                    "  printf 'v22.18.0\\n'\n"
                    "  return 0\n"
                    "}\n"
                ),
                "node=true\n",
                "/opt/fleet/node-22.18.0/bin\n",
            ),
            (
                "mismatched",
                (
                    "FLEET_NODE_VERSION=22.18.0\n"
                    "function /opt/fleet/node-22.18.0/bin/node() {\n"
                    "  printf 'v20.0.0\\n'\n"
                    "  return 0\n"
                    "}\n"
                ),
                "node=false\n",
                "",
            ),
            (
                "missing",
                "FLEET_NODE_VERSION=99.99.99\n",
                "node=false\n",
                "",
            ),
            (
                "nonzero_exit",
                (
                    "FLEET_NODE_VERSION=22.18.0\n"
                    "function /opt/fleet/node-22.18.0/bin/node() {\n"
                    "  printf 'v22.18.0\\n'\n"
                    "  return 1\n"
                    "}\n"
                ),
                "node=false\n",
                "",
            ),
        ]
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            image_environment_path = temporary_path / "image.env"

            for case_name, environment_content, expected_output, expected_path in cases:
                with self.subTest(case_name=case_name):
                    image_environment_path.write_text(
                        environment_content, encoding="utf-8"
                    )
                    returncode, _stdout, _stderr, output_content, path_content = (
                        self.run_script(
                            ["node"],
                            image_environment=image_environment_path,
                        )
                    )
                    self.assertEqual(returncode, 0)
                    self.assertEqual(output_content, expected_output)
                    self.assertEqual(path_content, expected_path)

    def test_detects_baked_go(self) -> None:
        cases = [
            (
                "matching",
                (
                    "FLEET_GO_VERSION=1.27.2\n"
                    "function /opt/fleet/go-1.27.2/bin/go() {\n"
                    "  printf 'go version go1.27.2 linux/amd64\\n'\n"
                    "  return 0\n"
                    "}\n"
                ),
                "go=true\n",
                "/opt/fleet/go-1.27.2/bin\n",
            ),
            (
                "mismatched",
                (
                    "FLEET_GO_VERSION=1.27.2\n"
                    "function /opt/fleet/go-1.27.2/bin/go() {\n"
                    "  printf 'go version go1.26.0 linux/amd64\\n'\n"
                    "  return 0\n"
                    "}\n"
                ),
                "go=false\n",
                "",
            ),
            (
                "missing",
                "FLEET_GO_VERSION=99.99.99\n",
                "go=false\n",
                "",
            ),
            (
                "nonzero_exit",
                (
                    "FLEET_GO_VERSION=1.27.2\n"
                    "function /opt/fleet/go-1.27.2/bin/go() {\n"
                    "  printf 'go version go1.27.2 linux/amd64\\n'\n"
                    "  return 1\n"
                    "}\n"
                ),
                "go=false\n",
                "",
            ),
        ]
        with tempfile.TemporaryDirectory() as temporary_directory:
            image_environment_path = Path(temporary_directory) / "image.env"
            for case_name, environment_content, expected_output, expected_path in cases:
                with self.subTest(case_name=case_name):
                    image_environment_path.write_text(
                        environment_content, encoding="utf-8"
                    )
                    returncode, _stdout, _stderr, output_content, path_content = (
                        self.run_script(
                            ["go"],
                            image_environment=image_environment_path,
                        )
                    )
                    self.assertEqual(returncode, 0)
                    self.assertEqual(output_content, expected_output)
                    self.assertEqual(path_content, expected_path)

    @pytest.mark.os_specific
    def test_detects_baked_python(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            image_environment_path = temporary_path / "image.env"

            cases = [
                (
                    "missing",
                    "FLEET_PYTHON_VERSION=99.99.99\n",
                    "python=false\n",
                    False,
                ),
                (
                    "mismatch",
                    (
                        "FLEET_PYTHON_VERSION=3.11.9\n"
                        "function /opt/fleet/python-3.11.9/bin/python() {\n"
                        "  printf 'Python 3.10.0\\n'\n"
                        "  return 0\n"
                        "}\n"
                    ),
                    "python=false\n",
                    False,
                ),
                (
                    "failed_probe",
                    (
                        "FLEET_PYTHON_VERSION=3.11.9\n"
                        "function /opt/fleet/python-3.11.9/bin/python() {\n"
                        "  printf 'Python 3.11.9\\n'\n"
                        "  return 1\n"
                        "}\n"
                    ),
                    "python=false\n",
                    False,
                ),
                (
                    "failed_venv",
                    (
                        "FLEET_PYTHON_VERSION=3.11.9\n"
                        "function /opt/fleet/python-3.11.9/bin/python() {\n"
                        '  if [[ "$1" == "--version" ]]; then\n'
                        "    printf 'Python 3.11.9\\n'\n"
                        "    return 0\n"
                        "  fi\n"
                        "  return 1\n"
                        "}\n"
                    ),
                    "python=false\n",
                    False,
                ),
                (
                    "successful_venv",
                    (
                        "FLEET_PYTHON_VERSION=3.11.9\n"
                        "function /opt/fleet/python-3.11.9/bin/python() {\n"
                        '  if [[ "$1" == "--version" ]]; then\n'
                        "    printf 'Python 3.11.9\\n'\n"
                        "    return 0\n"
                        "  fi\n"
                        f'  command "{sys.executable}" "$@"\n'
                        "}\n"
                    ),
                    "python=true\n",
                    True,
                ),
            ]

            for case_name, environment_content, expected_output, is_successful in cases:
                with self.subTest(case_name=case_name):
                    if is_successful and os.name != "posix":
                        self.skipTest(
                            "The real-venv fixture requires POSIX Python's bin/python layout; "
                            "Windows Python creates Scripts/python.exe"
                        )
                    runner_temp_path = temporary_path / f"runner_temp_{case_name}"
                    runner_temp_path.mkdir(parents=True, exist_ok=True)
                    image_environment_path.write_text(
                        environment_content, encoding="utf-8"
                    )

                    returncode, _stdout, _stderr, output_content, path_content = (
                        self.run_script(
                            ["python"],
                            image_environment=image_environment_path,
                            runner_temp=runner_temp_path,
                        )
                    )
                    self.assertEqual(returncode, 0)
                    self.assertEqual(output_content, expected_output)

                    if is_successful:
                        expected_bin_directory = (
                            runner_temp_path / "baked-python" / "bin"
                        )
                        self.assertEqual(path_content, f"{expected_bin_directory}\n")
                        virtual_environment_interpreter = (
                            expected_bin_directory / "python"
                        )
                        self.assertTrue(virtual_environment_interpreter.is_file())
                        self.assertTrue(
                            os.access(virtual_environment_interpreter, os.X_OK)
                        )

                        probe_process = run_captured(
                            [
                                str(virtual_environment_interpreter),
                                "-c",
                                "import sys; print(sys.prefix != sys.base_prefix)",
                            ],
                            timeout=HANG_GUARD_SECONDS,
                        )
                        self.assertEqual(probe_process.returncode, 0)
                        self.assertEqual(probe_process.stdout.strip(), "True")
                    else:
                        self.assertEqual(path_content, "")

    def test_detects_baked_shellcheck(self) -> None:
        cases = [
            ("matching", "0", 0, "shellcheck=true\n"),
            ("mismatch", "1", 0, "shellcheck=false\n"),
            ("nonzero_exit", "0", 1, "shellcheck=false\n"),
        ]
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            image_environment_path = temporary_path / "image.env"

            fake_bin_directory = temporary_path / "bin"
            fake_bin_directory.mkdir()
            fake_shellcheck = fake_bin_directory / "shellcheck"
            fake_shellcheck.write_text(
                "#!/bin/sh\n"
                'echo "version: 0.10.0"\n'
                'exit "${FAKE_SHELLCHECK_EXIT:-0}"\n',
                encoding="utf-8",
            )
            fake_shellcheck.chmod(fake_shellcheck.stat().st_mode | stat.S_IXUSR)

            for case_name, major_version, exit_code, expected_output in cases:
                with self.subTest(case_name=case_name):
                    image_environment_path.write_text(
                        f"SHELLCHECK_MAJOR={major_version}\n",
                        encoding="utf-8",
                    )
                    returncode, _stdout, _stderr, output_content, path_content = (
                        self.run_script(
                            ["shellcheck"],
                            image_environment=image_environment_path,
                            extra_environment={
                                "PATH": f"{fake_bin_directory}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                                "FAKE_SHELLCHECK_EXIT": str(exit_code),
                            },
                        )
                    )
                    self.assertEqual(returncode, 0)
                    self.assertEqual(output_content, expected_output)
                    self.assertEqual(path_content, "")

    def test_detects_baked_source_trees(self) -> None:
        cmake_text = (REPO_ROOT / "cpp" / "CMakeLists.txt").read_text(encoding="utf-8")
        pins = dict(
            re.findall(
                r"FetchContent_Declare\(\s*(\w+)\s.*?GIT_TAG v([0-9.]+)",
                cmake_text,
                re.S,
            )
        )
        zstd, simdjson = pins["zstd"], pins["simdjson"]
        good_changelog = f"V{zstd} (date)\n"
        good_header = f'#define SIMDJSON_VERSION "{simdjson}"\n'
        cases = [
            ("matching", zstd, good_changelog, simdjson, good_header, True, True),
            (
                "zstd_version_not_first_line",
                zstd,
                f"V9.9.9 (date)\nV{zstd} (old)\n",
                simdjson,
                good_header,
                False,
                True,
            ),
            (
                "simdjson_header_wrong",
                zstd,
                good_changelog,
                simdjson,
                '#define SIMDJSON_VERSION "0.0.1"\n',
                True,
                False,
            ),
            (
                "image_version_differs_from_cmake_pin",
                "0.0.1",
                "V0.0.1 (date)\n",
                "0.0.1",
                '#define SIMDJSON_VERSION "0.0.1"\n',
                False,
                False,
            ),
        ]
        for (
            case_name,
            zstd_tree,
            changelog,
            simdjson_tree,
            header,
            zstd_ok,
            simdjson_ok,
        ) in cases:
            with (
                self.subTest(case_name=case_name),
                tempfile.TemporaryDirectory() as temporary_directory,
            ):
                root = Path(temporary_directory)
                zstd_root = root / f"zstd-source-{zstd_tree}"
                simdjson_root = root / f"simdjson-source-{simdjson_tree}"
                (simdjson_root / "include" / "simdjson").mkdir(parents=True)
                zstd_root.mkdir()
                (zstd_root / "CHANGELOG").write_text(changelog, encoding="utf-8")
                (
                    simdjson_root / "include" / "simdjson" / "simdjson_version.h"
                ).write_text(header, encoding="utf-8")
                image_environment_path = root / "image.env"
                image_environment_path.write_text(
                    f"FLEET_ZSTD_SOURCE_VERSION={zstd_tree}\n"
                    f"FLEET_SIMDJSON_SOURCE_VERSION={simdjson_tree}\n",
                    encoding="utf-8",
                )
                returncode, _stdout, _stderr, output_content, _path = self.run_script(
                    ["zstd_source", "simdjson_source"],
                    image_environment=image_environment_path,
                    extra_environment={"FLEET_SOURCE_ROOT": root.as_posix()},
                )
                self.assertEqual(returncode, 0)
                self.assertEqual(
                    output_content,
                    f"zstd_source={str(zstd_ok).lower()}\nsimdjson_source={str(simdjson_ok).lower()}\n",
                )
                expected_environment = ""
                if zstd_ok:
                    expected_environment += (
                        f"WALKER_ZSTD_SOURCE_DIR={root.as_posix()}/{zstd_root.name}\n"
                    )
                if simdjson_ok:
                    expected_environment += f"WALKER_SIMDJSON_SOURCE_DIR={root.as_posix()}/{simdjson_root.name}\n"
                self.assertEqual(self.last_environment_content, expected_environment)

    def test_reports_false_for_source_trees_outside_fleet_image(self) -> None:
        returncode, _stdout, _stderr, output_content, _path = self.run_script(
            ["zstd_source", "simdjson_source"]
        )
        self.assertEqual(returncode, 0)
        self.assertEqual(output_content, "zstd_source=false\nsimdjson_source=false\n")
        self.assertEqual(self.last_environment_content, "")


class QualityGoLintWorkflowTests(unittest.TestCase):
    @staticmethod
    def _quality_job() -> str:
        workflow = (REPO_ROOT / ".gitea" / "workflows" / "ci.yml").read_text(
            encoding="utf-8"
        )
        after_quality = workflow.split("  quality:\n", 1)[1]
        return after_quality.split("\n  detect-changes:\n", 1)[0]

    @classmethod
    def _extract_step(cls, step_name: str) -> str:
        quality = cls._quality_job()
        after_step = quality.split(f"- name: {step_name}\n", 1)[1]
        return after_step.split("\n      - ", 1)[0]

    @staticmethod
    def _extract_run_script(step: str) -> str:
        return textwrap.dedent(step.split("run: |\n", 1)[1])

    @staticmethod
    def _write_executable(path: Path, body: str) -> None:
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def test_quality_workflow_wires_baked_go_and_module_scoped_lint(self) -> None:
        quality = self._quality_job()
        toolchain_step = self._extract_step("Put the baked Node and Go on PATH")
        self.assertIn("bash ci/baked-toolchain.sh node go", toolchain_step)
        self.assertIn("for tool in node go;", toolchain_step)

        go_lint_step = self._extract_step("Run Go lint")
        self.assertIn("working-directory: go", go_lint_step)
        self.assertIn("GOTOOLCHAIN: local", go_lint_step)
        self.assertIn("GOFLAGS: -mod=readonly", go_lint_step)
        self.assertIn("go version", go_lint_step)
        self.assertIn("golangci-lint --version", go_lint_step)
        self.assertIn("golangci-lint run --show-stats=true ./...", go_lint_step)

        aislop_step = self._extract_step("Run aislop quality gate")
        self.assertIn('node "$RUNNER_TEMP/aislop/dist/cli.js" ci .', aislop_step)
        self.assertNotIn("actions/setup-go", quality)

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises bash workflow step")
    def test_baked_toolchain_step_fails_when_go_is_missing(self) -> None:
        step_script = self._extract_run_script(
            self._extract_step("Put the baked Node and Go on PATH")
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            tmp = Path(temporary_directory)
            image_env = tmp / "image.env"
            image_env.write_text(
                "FLEET_NODE_VERSION=24.11.0\n"
                "function /opt/fleet/node-24.11.0/bin/node() {\n"
                "  printf 'v24.11.0\\n'\n"
                "  return 0\n"
                "}\n"
                "FLEET_GO_VERSION=99.99.99\n",
                encoding="utf-8",
            )
            github_output = tmp / "github_output"
            github_path = tmp / "github_path"
            github_output.touch()
            github_path.touch()
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "FLEET_IMAGE_ENV": str(image_env),
                "GITHUB_OUTPUT": str(github_output),
                "GITHUB_PATH": str(github_path),
            }
            completed = run_captured(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step_script],
                cwd=str(REPO_ROOT),
                env=env,
                timeout=HANG_GUARD_SECONDS,
            )
            self.assertNotEqual(
                completed.returncode, 0, completed.stdout + completed.stderr
            )
            self.assertIn("go", completed.stderr)

    @pytest.mark.os_specific
    @unittest.skipUnless(os.name == "posix", "exercises bash workflow step")
    def test_go_lint_step_handoff_and_failure_modes(self) -> None:
        step_script = self._extract_run_script(self._extract_step("Run Go lint"))
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            go_dir = base / "go"
            go_dir.mkdir()
            go_bin = base / "go-bin"
            go_bin.mkdir()
            lint_bin = base / "lint-bin"
            lint_bin.mkdir()
            self._write_executable(
                go_bin / "go",
                "#!/bin/sh\nprintf 'go version go1.27.2 linux/amd64\\n'\n",
            )
            self._write_executable(
                lint_bin / "golangci-lint",
                "#!/bin/sh\n"
                'if [ "$1" = "--version" ]; then\n'
                "  printf 'golangci-lint has version 2.15.0 built with go1.27.0\\n'\n"
                "  exit 0\n"
                "fi\n"
                'command -v go >/dev/null || { echo "go missing on PATH" >&2; exit 2; }\n'
                'case "$PWD" in */go) ;; *) echo "bad cwd: $PWD" >&2; exit 2 ;; esac\n'
                '[ "${GOTOOLCHAIN:-}" = "local" ] || { echo "bad GOTOOLCHAIN" >&2; exit 2; }\n'
                '[ "${GOFLAGS:-}" = "-mod=readonly" ] || { echo "bad GOFLAGS" >&2; exit 2; }\n'
                'if [ "${STUB_LINT_MODE:-ok}" = "startup_error" ]; then\n'
                '  echo "Error: Go language version mismatch" >&2\n'
                "  exit 3\n"
                "fi\n"
                'if [ "${STUB_LINT_MODE:-ok}" = "findings" ]; then\n'
                '  echo "main.go:1:1: lint finding (errcheck)"\n'
                "  exit 1\n"
                "fi\n"
                'printf "0 issues.\\n"\n',
            )
            base_env = {
                "GOTOOLCHAIN": "local",
                "GOFLAGS": "-mod=readonly",
            }
            cases = [
                ("pass_with_path_handoff", f"{go_bin}:{lint_bin}", "ok", 0),
                ("missing_go_on_path", str(lint_bin), "ok", None),
                ("golangci_lint_absent", str(go_bin), "ok", None),
                (
                    "golangci_lint_startup_failure",
                    f"{go_bin}:{lint_bin}",
                    "startup_error",
                    3,
                ),
                ("golangci_lint_findings", f"{go_bin}:{lint_bin}", "findings", 1),
            ]
            bash_bin = shutil.which("bash") or "/bin/bash"
            for case_name, path_value, mode, expected_code in cases:
                with self.subTest(case_name=case_name):
                    env = {**base_env, "PATH": path_value, "STUB_LINT_MODE": mode}
                    completed = run_captured(
                        [
                            bash_bin,
                            "--noprofile",
                            "--norc",
                            "-eo",
                            "pipefail",
                            "-c",
                            step_script,
                        ],
                        cwd=str(go_dir),
                        env=env,
                        timeout=HANG_GUARD_SECONDS,
                    )
                    if expected_code == 0:
                        self.assertEqual(completed.returncode, 0, completed.stderr)
                        self.assertIn("go version go1.27.2", completed.stdout)
                        self.assertIn(
                            "golangci-lint has version 2.15.0", completed.stdout
                        )
                        self.assertIn("0 issues.", completed.stdout)
                    elif expected_code is not None:
                        self.assertEqual(
                            completed.returncode,
                            expected_code,
                            completed.stdout + completed.stderr,
                        )
                    else:
                        self.assertNotEqual(
                            completed.returncode, 0, completed.stdout + completed.stderr
                        )


if __name__ == "__main__":
    unittest.main()
