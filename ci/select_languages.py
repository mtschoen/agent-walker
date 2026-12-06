#!/usr/bin/env python3
"""Select native implementations affected by a set of changed paths."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterable, Sequence


LANGUAGES = ("rust", "cpp", "go", "zig")
CROSS_LANGUAGE_PREFIXES = ("shared/", ".gitea/", "ci/")
CROSS_LANGUAGE_FILES = {"SPEC.md"}
IGNORED_PREFIXES = (".aislop/",)
BENCHMARK_ONLY_FILES = frozenset(
    {
        "shared/bench.py",
        "shared/bench_board.py",
        "shared/generate_perf_corpus.py",
        "shared/perf_corpus_roots.py",
        "ci/test_bench_board.py",
        "ci/test_perf_corpus.py",
    }
)
DOCUMENTATION_PREFIXES = ("docs/",)
DOCUMENTATION_SUFFIX = ".md"


def select_languages(
    changed_paths: Iterable[str],
    *,
    force_all: bool = False,
    diff_status: int = 0,
) -> tuple[str, ...]:
    """Return affected implementations in conformance argument order."""
    if force_all or diff_status != 0:
        return LANGUAGES

    selected: set[str] = set()
    saw_path = False
    for raw_path in changed_paths:
        path = raw_path.removeprefix("./")
        if not path:
            continue
        saw_path = True
        if path.startswith(IGNORED_PREFIXES) or path in BENCHMARK_ONLY_FILES:
            continue
        if path in CROSS_LANGUAGE_FILES or path.startswith(CROSS_LANGUAGE_PREFIXES):
            return LANGUAGES
        if path.startswith(DOCUMENTATION_PREFIXES) or path.endswith(
            DOCUMENTATION_SUFFIX
        ):
            continue
        for language in LANGUAGES:
            if path.startswith(f"{language}/"):
                selected.add(language)
                break
        else:
            return LANGUAGES

    if not saw_path:
        return LANGUAGES
    return tuple(language for language in LANGUAGES if language in selected)


def format_outputs(selected_languages: Sequence[str]) -> str:
    """Format values for appending to the GitHub Actions output file."""
    selected = set(selected_languages)
    lines = [
        *(f"{language}={str(language in selected).lower()}" for language in LANGUAGES),
        f"any={str(bool(selected)).lower()}",
    ]
    return "\n".join(lines) + "\n"


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--all",
        action="store_true",
        dest="force_all",
        help="select all implementations for a manual workflow run",
    )
    parser.add_argument(
        "--diff-status",
        type=int,
        default=0,
        help="exit status of git diff; non-zero selects all implementations",
    )
    options = parser.parse_args(arguments)
    changed_paths = (os.fsdecode(path) for path in sys.stdin.buffer.read().split(b"\0"))
    selected = select_languages(
        changed_paths,
        force_all=options.force_all,
        diff_status=options.diff_status,
    )
    sys.stdout.write(format_outputs(selected))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
