"""JUnit XML of the native Go, C++ and Rust unit tests, for CI test timings.

The runner image has no gotestsum, go-junit-report or cargo2junit, so these
converters read what the stock toolchains print:

- Go: ``go test -json`` events, with a time per test.
- C++: the ``test-start:`` / ``test-time:`` lines of cpp/tests/test_timing.hpp,
  with a time per test.
- Rust: stable libtest prints an outcome per test but NO time per test
  (``--report-time`` and JSON output are unstable), only one per test binary.
  Each binary therefore gets one "(whole test binary)" case with that time and
  every test's outcome in its ``system-out``. Only failed and skipped tests get
  cases of their own, without a time: a timing reader records a missing time as
  zero, which would be an invented number for each passing test.

Each language is written to ``unit-<lang>.junit.xml`` with ``classname``
starting ``unit.<lang>``, apart from the harness's ``conformance-<lang>``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from coverage_common import JUNIT_DIRECTORY_ENV

WHOLE_BINARY = "(whole test binary)"
_GO_OUTCOMES = {"pass": "passed", "fail": "failed", "skip": "skipped"}
_RUST_OUTCOMES = {"ok": "passed", "FAILED": "failed", "ignored": "skipped"}
_OUTCOME_TAGS = {"failed": "failure", "error": "error", "skipped": "skipped"}

_RUST_TARGET = re.compile(r"^\s+Running (?:unittests )?(\S+) \(", re.MULTILINE)
_RUST_BLOCK = re.compile(r"^running \d+ tests?$", re.MULTILINE)
_RUST_TEST = re.compile(r"^test (.+?)(?: - should panic)? \.\.\. (ok|FAILED|ignored)\b")
_RUST_RESULT = re.compile(
    r"^test result: (ok|FAILED)\..* finished in ([0-9]+\.[0-9]+)s", re.MULTILINE
)


@dataclass
class Case:
    classname: str
    name: str
    seconds: float | None  # None: the toolchain reported no time
    outcome: str  # "passed" | "failed" | "skipped" | "error"
    message: str = ""
    output: str = ""


def _go_lines(output: str) -> Iterator[tuple[str, dict | None]]:
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        yield line, event if isinstance(event, dict) else None


def go_output_text(output: str) -> str:
    """The human-readable log that ``go test -json`` wraps in events."""
    return "".join(
        f"{line}\n" if event is None else str(event.get("Output", ""))
        for line, event in _go_lines(output)
    )


def go_cases(output: str) -> list[Case]:
    cases: list[Case] = []
    unfinished: dict[tuple[str, str], None] = {}
    failed_packages: dict[str, float] = {}
    for _line, event in _go_lines(output):
        if event is None:
            continue
        action, name = event.get("Action"), event.get("Test")
        package = str(event.get("Package", ""))
        if name is None:
            if action == "fail":
                failed_packages[package] = float(event.get("Elapsed", 0))
        elif action == "run":
            unfinished[package, name] = None
        elif action in _GO_OUTCOMES:
            unfinished.pop((package, name), None)
            seconds = float(event.get("Elapsed", 0))
            case = Case(f"unit.go.{package}", name, seconds, _GO_OUTCOMES[action])
            cases.append(case)
    cases += [
        Case(f"unit.go.{package}", name, None, "error") for package, name in unfinished
    ]
    # A package can fail with no failing test (build failure, TestMain, race).
    explained = {
        case.classname for case in cases if case.outcome in ("failed", "error")
    }
    cases += [
        Case(f"unit.go.{package}", "(package)", seconds, "error")
        for package, seconds in failed_packages.items()
        if f"unit.go.{package}" not in explained
    ]
    return cases


def _cpp_time(line: str, started: str) -> float | None:
    fields = line.split()
    if len(fields) != 3 or fields[1] != started:
        return None
    try:
        return float(fields[2])
    except ValueError:
        return None


def cpp_cases(output: str) -> list[Case]:
    cases: list[Case] = []
    started, failures, skipped = "", [], False
    for line in output.splitlines():
        if line.startswith("test-start: "):
            started = line[len("test-start: ") :].strip()
            failures, skipped = [], False
        elif line.startswith("FAIL: "):
            failures.append(line[len("FAIL: ") :])
        elif line.startswith("  skip: "):
            skipped = True
        elif line.startswith("test-time: ") and started:
            seconds = _cpp_time(line, started)
            if seconds is None:
                continue
            outcome = "failed" if failures else "skipped" if skipped else "passed"
            message = "; ".join(failures)
            cases.append(Case("unit.cpp", started, seconds, outcome, message))
            started = ""
    if started:
        cases.append(Case("unit.cpp", started, None, "error"))
    return cases


def _rust_tests(block: str) -> list[tuple[str, str]]:
    tests = []
    for line in block.splitlines():
        if line == "failures:":
            break  # what follows includes the failing tests' own output
        match = _RUST_TEST.match(line)
        if match:
            tests.append((match[1], _RUST_OUTCOMES[match[2]]))
    return tests


def _rust_binary_cases(target: str, block: str) -> list[Case]:
    classname = f"unit.rust.{target}"
    tests = _rust_tests(block)
    result = _RUST_RESULT.search(block)
    failed = ", ".join(name for name, outcome in tests if outcome == "failed")
    listing = "\n".join(f"{name}: {outcome}" for name, outcome in tests)
    if result is None:
        outcome, seconds = "error", None
    else:
        outcome, seconds = _RUST_OUTCOMES[result[1]], float(result[2])
    whole = Case(classname, WHOLE_BINARY, seconds, outcome, failed, listing)
    return [whole] + [
        Case(classname, name, None, outcome)
        for name, outcome in tests
        if outcome != "passed"
    ]


def rust_cases(stdout: str, stderr: str) -> list[Case]:
    """Cases from ``cargo test --no-fail-fast``.

    Cargo names each binary on stderr and libtest reports on stdout; binaries
    run one at a time, so the two lists pair up in order.
    """
    blocks = _RUST_BLOCK.split(stdout)[1:]
    cases: list[Case] = []
    for index, target in enumerate(_RUST_TARGET.findall(stderr)):
        block = blocks[index] if index < len(blocks) else ""
        cases += _rust_binary_cases(target.replace("\\", "/"), block)
    return cases


def _case_element(suite: ElementTree.Element, case: Case) -> None:
    element = ElementTree.SubElement(
        suite, "testcase", classname=case.classname, name=case.name
    )
    if case.seconds is not None:
        element.set("time", f"{case.seconds:.3f}")
    if case.outcome in _OUTCOME_TAGS:
        child = ElementTree.SubElement(element, _OUTCOME_TAGS[case.outcome])
        if case.message:
            child.set("message", case.message)
    if case.output:
        ElementTree.SubElement(element, "system-out").text = case.output


def write_report(environment: Mapping[str, str], lang: str, cases: list[Case]) -> None:
    """Write ``unit-<lang>.junit.xml`` when ``--junit-dir`` asked for timings."""
    directory = environment.get(JUNIT_DIRECTORY_ENV)
    if not directory:
        return
    root = ElementTree.Element("testsuites")
    suite = ElementTree.SubElement(root, "testsuite", name=f"unit.{lang}")
    for case in cases:
        _case_element(suite, case)
    path = Path(directory) / f"unit-{lang}.junit.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    ElementTree.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
