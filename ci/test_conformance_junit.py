from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

import pytest

SHARED_DIRECTORY = Path(__file__).resolve().parent.parent / "shared"
if str(SHARED_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(SHARED_DIRECTORY))

import conformance
import conformance_junit
import coverage
import coverage_common
from process_safe import ProcessResult


class FakeClock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def __call__(self) -> float:
        return self.seconds


def rows(path: Path) -> list[tuple[str, str, str, bool]]:
    return [
        (
            case.get("classname"),
            case.get("name"),
            case.get("time"),
            case.find("failure") is None,
        )
        for case in ElementTree.parse(path).getroot().iter("testcase")
    ]


class TakeFlagTests(unittest.TestCase):
    def test_flag_and_value_are_removed(self) -> None:
        self.assertEqual(
            conformance_junit.take_flag(["go", "--junit-xml", "out.xml", "zig"]),
            (Path("out.xml"), ["go", "zig"]),
        )
        self.assertEqual(conformance_junit.take_flag(["go"]), (None, ["go"]))

    def test_flag_without_a_path_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            conformance_junit.take_flag(["--junit-xml"])


class ConformanceRunTests(unittest.TestCase):
    def test_run_writes_one_case_per_check_and_implementation(self) -> None:
        clock = FakeClock()

        def check_slow(*_arguments: object) -> bool:
            clock.seconds += 2.5
            return True

        def check_crashes(*_arguments: object) -> bool:
            clock.seconds += 0.25
            raise RuntimeError("boom")

        recorder = conformance_junit.Recorder(clock)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "nested" / "result.junit.xml"
            with (
                patch.object(
                    sys,
                    "argv",
                    ["conformance.py", "go", "--sequential", "--junit-xml", str(path)],
                ),
                patch.object(
                    conformance,
                    "CHECKS",
                    (
                        (check_slow, False, "portable"),
                        (check_crashes, False, "platform"),
                    ),
                ),
                patch.object(conformance, "find_binary", return_value=Path("walker")),
                patch.object(conformance_junit, "Recorder", return_value=recorder),
                redirect_stdout(io.StringIO()),
                self.assertRaises(SystemExit) as exit_status,
            ):
                conformance.main()
            self.assertEqual(exit_status.exception.code, 1)
            self.assertEqual(
                rows(path),
                [
                    ("conformance.go", "check_crashes", "0.250", False),
                    ("conformance.go", "check_slow", "2.500", True),
                ],
            )


@pytest.mark.parametrize(
    ("suite", "selected"),
    [
        ([], ("portable", "platform")),
        (["--suite", "full"], ("portable", "platform")),
        (["--suite", "portable"], ("portable",)),
        (["--suite", "platform"], ("platform",)),
    ],
    ids=["default", "full", "portable", "platform"],
)
@pytest.mark.parametrize("workers", [["--sequential"], ["--workers", "2"]])
def test_selected_checks_execute_and_report_for_each_language(
    suite, selected, workers, tmp_path, monkeypatch, capsys
):
    def check_portable(lang, _binary):
        print(f"{lang} portable")
        return True

    def check_platform(lang, _binary):
        print(f"{lang} platform")
        return True

    checks = ((check_portable, False, "portable"), (check_platform, False, "platform"))
    path = tmp_path / "result.junit.xml"
    languages = ("go", "rust")
    args = [*languages, *suite, *workers, "--junit-xml", str(path)]
    monkeypatch.setattr(sys, "argv", ["conformance.py", *args])
    monkeypatch.setattr(conformance, "CHECKS", checks)
    monkeypatch.setattr(conformance, "find_binary", lambda _lang: Path("walker"))
    with pytest.raises(SystemExit) as exit_status:
        conformance.main()
    assert exit_status.value.code == 0
    output = capsys.readouterr().out.splitlines()
    actual = [line for line in output if line.startswith(("go ", "rust "))]
    assert actual == [f"{lang} {name}" for lang in languages for name in selected]
    cases = [(classname, name, passed) for classname, name, _, passed in rows(path)]
    assert sorted(cases) == sorted(
        (f"conformance.{lang}", f"check_{name}", True)
        for lang in languages
        for name in selected
    )


class CoveragePassThroughTests(unittest.TestCase):
    def test_junit_dir_flag_sets_the_collector_environment(self) -> None:
        with patch.dict(os.environ):
            remaining, _jobs = coverage._take_run_options(
                ["go", "--junit-dir", "results", "zig"]
            )
            self.assertEqual(remaining, ["go", "zig"])
            self.assertEqual(
                os.environ[coverage_common.JUNIT_DIRECTORY_ENV],
                str(Path("results").resolve()),
            )

    def test_junit_dir_flag_without_a_directory_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "--junit-dir needs a directory"):
            coverage._take_run_options(["--junit-dir"])

    def test_junit_directory_reaches_the_harness_command(self) -> None:
        commands: list[list[str]] = []

        def runner(command: list[str], **_keywords: object) -> ProcessResult:
            commands.append(command)
            return ProcessResult(0, "", "")

        with patch.object(coverage_common, "run", runner):
            coverage_common.run_conformance("go", {})
            coverage_common.run_conformance(
                "go", {coverage_common.JUNIT_DIRECTORY_ENV: "results"}
            )
        self.assertNotIn("--junit-xml", commands[0])
        self.assertEqual(
            commands[1][-2:],
            ["--junit-xml", str(Path("results") / "conformance-go.junit.xml")],
        )


if __name__ == "__main__":
    unittest.main()
