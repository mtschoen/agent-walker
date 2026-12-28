#!/usr/bin/env python3
"""Post the pr-crew/coverage commit status from CI (stdlib only).

Reads the cumulative coverage percent from coverage/summary.json (emitted by
shared/coverage.py) and POSTs it as a Gitea commit status (context=
pr-crew/coverage) on $GITHUB_SHA using the auto $GITHUB_TOKEN.

Modeled on projdash/ci/post-coverage-status.py - same status-post shape so
the percent shows up as its own check line on the PR (the workflow job's
own status line cannot be re-described per-run).

The llamabox Gitea instance serves a publicly-trusted Let's Encrypt cert,
so urllib's default verification validates it with no custom CA handling.

On any read/parse failure it posts state=error and exits 0 so an
`if: always()` step does not double-fail the job. A POST/network failure
DOES raise, with one exception: HTTP 403 on a pull_request run. Gitea gives
fork and AGit pull requests a read-only job token, so the status cannot be
written; the script prints a notice that the percent is not posted and exits
0. A 403 on any other event still raises. Outside CI (no GITHUB_* env), it
prints and skips cleanly.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SUMMARY = ROOT / "coverage" / "summary.json"
EXPECTED_LANGS = ("rust", "cpp", "go", "zig")


def _post(state: str, description: str) -> bool:
    """POST the status; return False when a read-only PR token forbids it."""
    server = os.environ["GITHUB_SERVER_URL"]
    repository = os.environ["GITHUB_REPOSITORY"]
    sha = os.environ["GITHUB_SHA"]
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    api_url = os.environ.get("GITHUB_API_URL")
    if api_url:
        status_url = f"{api_url}/repos/{repository}/statuses/{sha}"
    else:
        status_url = f"{server}/api/v1/repos/{repository}/statuses/{sha}"
    body = json.dumps(
        {
            "context": "pr-crew/coverage",
            "state": state,
            "description": description,
            "target_url": f"{server}/{repository}/actions/runs/{run_id}",
        }
    ).encode()
    request = urllib.request.Request(
        status_url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"token {os.environ['GITHUB_TOKEN']}",
            "Content-Type": "application/json",
        },
    )
    try:
        urllib.request.urlopen(request).read()
    except urllib.error.HTTPError as error:
        if error.code == 403 and os.environ.get("GITHUB_EVENT_NAME") == "pull_request":
            print(
                "post-coverage-status: the job token is read-only for fork and "
                "AGit pull requests (HTTP 403); coverage percent not posted"
            )
            return False
        raise
    return True


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_summary(summary: object) -> tuple[float, int, int, int]:
    if not isinstance(summary, dict):
        raise ValueError("summary must be a JSON object")
    per_impl = summary.get("per_impl")
    if not isinstance(per_impl, list):
        raise ValueError("per_impl must be a list")

    seen: set[str] = set()
    sum_covered = 0
    sum_total = 0
    for row in per_impl:
        if not isinstance(row, dict):
            raise ValueError("per_impl entry must be an object")
        lang = row.get("lang")
        if not isinstance(lang, str) or lang not in EXPECTED_LANGS:
            raise ValueError(f"unexpected implementation: {lang!r}")
        if lang in seen:
            raise ValueError(f"duplicate implementation: {lang}")
        seen.add(lang)
        covered = row.get("covered")
        total = row.get("total")
        if not (_is_int(covered) and _is_int(total)):
            raise ValueError(f"non-integer counts for {lang}")
        if total <= 0 or covered < 0 or covered > total:
            raise ValueError(f"invalid counts for {lang}: {covered}/{total}")
        sum_covered += covered
        sum_total += total

    if seen != set(EXPECTED_LANGS):
        missing = sorted(set(EXPECTED_LANGS) - seen)
        raise ValueError(f"incomplete per_impl rows; missing: {', '.join(missing)}")

    measured_impls = summary.get("measured_impls")
    cum_cov = summary.get("cumulative_covered")
    cum_tot = summary.get("cumulative_total")
    cum_pct = summary.get("cumulative_percent")
    if not (_is_int(measured_impls) and measured_impls == len(EXPECTED_LANGS)):
        raise ValueError(f"measured_impls must equal {len(EXPECTED_LANGS)}")
    if not (_is_int(cum_cov) and _is_int(cum_tot)):
        raise ValueError("cumulative counts must be integers")
    if cum_cov != sum_covered or cum_tot != sum_total or cum_tot <= 0:
        raise ValueError("cumulative counts do not match per_impl totals")
    if not _is_number(cum_pct):
        raise ValueError("cumulative_percent must be numeric")
    expected_pct = round(100.0 * sum_covered / sum_total, 2)
    if abs(float(cum_pct) - expected_pct) > 1e-6:
        raise ValueError(
            f"cumulative_percent {cum_pct} does not match pooled {expected_pct:.2f}"
        )
    return float(cum_pct), cum_cov, cum_tot, measured_impls


def _description(summary: dict) -> str:
    pct, cov, tot, n = _validate_summary(summary)
    return f"{pct:.2f}% cumulative ({cov}/{tot} pooled across {n} impls)"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--summary", default=str(DEFAULT_SUMMARY), help="path to coverage/summary.json"
    )
    arguments = parser.parse_args(argv[1:])

    # Off-CI guard - running locally without GITHUB_* env should not crash.
    if "GITHUB_SHA" not in os.environ or "GITHUB_TOKEN" not in os.environ:
        print("post-coverage-status: GITHUB_* env not set - skipping (not in CI)")
        return 0

    try:
        summary = json.loads(Path(arguments.summary).read_text())
        description = _description(summary)
    except Exception as error:  # measurement failed -> post error, exit 0
        print(f"coverage summary unreadable: {error}", file=sys.stderr)
        _post("error", "coverage summary unreadable")
        return 0

    if _post("success", description):
        print(f"posted pr-crew/coverage success: {description}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
