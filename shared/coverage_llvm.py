"""Fold llvm-cov export JSON into per-line coverage summaries."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def accumulate_region_lines(
    export_json: str,
    per_file_lines: dict[str, dict[int, bool]],
    exclude: str | None = None,
) -> None:
    """Fold one `llvm-cov export` blob's per-function region detail into a
    {filename -> {line -> covered}} map with OR semantics: if any region from
    any export covers a line, the line is covered. Used to union coverage
    across multiple binaries built from the same sources (llvm-cov's own
    multi-object report treats each binary's copy of a function as a separate
    instantiation, which misreports lines missed in only one copy)."""
    import re as _re

    exclude_re = _re.compile(exclude) if exclude else None
    data = json.loads(export_json)
    block = data["data"][0]
    for fun in block.get("functions", []):
        filenames = fun.get("filenames", [])
        if not filenames:
            continue
        filename = filenames[0]
        # -ignore-filename-regex only filters the export's `files` array;
        # the `functions` detail still carries vendored/test sources.
        if exclude_re and exclude_re.search(filename):
            continue
        lines = per_file_lines.setdefault(filename, {})
        for region in fun.get("regions", []):
            # llvm-cov region tuple: [LineStart, ColStart, LineEnd, ColEnd,
            # ExecutionCount, FileID, ExpandedFileID, Kind]
            if len(region) < 5:
                continue
            line_start, line_end, count = region[0], region[2], region[4]
            covered = count > 0
            for ln in range(line_start, line_end + 1):
                lines[ln] = lines.get(ln, False) or covered


def summarize_lines(
    per_file_lines: dict[str, dict[int, bool]], cutoffs: dict[str, int] | None = None
) -> tuple[int, int, list[tuple[str, int, int]]]:
    """Reduce a line map to (covered, total, per-file rows), optionally
    dropping lines at/after a per-file cutoff (the rust #[cfg(test)] marker)."""
    norm_cutoffs = {
        os.path.normcase(os.path.normpath(path)): cutoff
        for path, cutoff in (cutoffs or {}).items()
    }
    total = 0
    covered_count = 0
    files: list[tuple[str, int, int]] = []
    for filename, lines in per_file_lines.items():
        norm_name = os.path.normcase(os.path.normpath(filename))
        cutoff = norm_cutoffs.get(norm_name, sys.maxsize)
        file_total = 0
        file_covered = 0
        for ln, line_covered in lines.items():
            if ln >= cutoff:
                continue
            file_total += 1
            if line_covered:
                file_covered += 1
        if file_total > 0:
            total += file_total
            covered_count += file_covered
            files.append((Path(filename).name, file_covered, file_total))
    files.sort()
    return covered_count, total, files


def llvm_lines_excluding_tests(
    export_json: str, test_starts: dict[str, int]
) -> tuple[int, int, list[tuple[str, int, int]]]:
    """Line summary from full region detail, excluding line ranges at or
    beyond each file's #[cfg(test)] marker so test-module instrumentation is
    removed from both numerator and denominator."""
    per_file_lines: dict[str, dict[int, bool]] = {}
    accumulate_region_lines(export_json, per_file_lines)
    return summarize_lines(per_file_lines, test_starts)
