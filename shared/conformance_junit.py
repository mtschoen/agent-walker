"""Opt-in JUnit XML of the conformance run, for CI test timings.

One testcase per check and implementation: ``classname`` is
``conformance.<lang>``, ``name`` is the check function, ``time`` is how long it
ran. Checks run concurrently, so a duration includes any contention with the
others; ``--sequential`` gives uncontended ones.
"""

from __future__ import annotations

import functools
import time
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree

FLAG = "--junit-xml"
Clock = Callable[[], float]


def take_flag(arguments: list[str]) -> tuple[Path | None, list[str]]:
    """Split ``--junit-xml <path>`` off the harness arguments."""
    if FLAG not in arguments:
        return None, arguments
    index = arguments.index(FLAG)
    if index + 1 >= len(arguments):
        raise ValueError(f"{FLAG} needs a path")
    return Path(arguments[index + 1]), arguments[:index] + arguments[index + 2 :]


class Recorder:
    def __init__(
        self,
        clock: Clock = time.monotonic,  # noqa: TID251 - reported duration, never asserted
    ) -> None:
        self.clock = clock
        self.results: list[tuple[str, str, float, bool]] = []

    def timed(self, lang: str, check: Callable[..., bool]) -> Callable[..., bool]:
        """`check`, recording its duration and outcome even when it raises."""

        @functools.wraps(check)
        def run(*arguments: object) -> bool:
            started = self.clock()
            passed = False
            try:
                passed = check(*arguments)
                return passed
            finally:
                elapsed = self.clock() - started
                self.results.append((lang, check.__name__, elapsed, passed))

        return run

    def write(self, path: Path) -> None:
        root = ElementTree.Element("testsuites")
        suites: dict[str, ElementTree.Element] = {}
        for lang, name, seconds, passed in sorted(self.results):
            classname = f"conformance.{lang}"
            if lang not in suites:
                suites[lang] = ElementTree.SubElement(root, "testsuite", name=classname)
            case = ElementTree.SubElement(
                suites[lang],
                "testcase",
                classname=classname,
                name=name,
                time=f"{seconds:.3f}",
            )
            if not passed:
                ElementTree.SubElement(case, "failure", message="check failed")
        path.parent.mkdir(parents=True, exist_ok=True)
        ElementTree.ElementTree(root).write(
            path, encoding="utf-8", xml_declaration=True
        )
