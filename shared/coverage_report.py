"""TEST-REPORT.md and summary.json generation for the coverage driver."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from coverage_common import REPORT, SUMMARY, Result, git_describe


def cumulative_percent(measured: list[Result]) -> tuple[float, int, int]:
    """Pool covered/total across measured impls and return (percent, covered,
    total). Mirrors projdash/ci/post-coverage-status.py's cobertura-merge
    approach: union the per-source numbers and report one rolled-up percent.
    Mixed metrics (rust/cpp/zig 'lines', go 'statements') are pooled as-is —
    the rolled-up number is a CI-glance summary, not a strict apples-to-apples
    line count."""
    covered = sum(r.covered for r in measured)
    total = sum(r.total for r in measured)
    return (100.0 * covered / total if total else 0.0), covered, total


def write_summary_json(results: list[Result]) -> None:
    """Emit coverage/summary.json with the cumulative + per-impl numbers.
    ci/post-coverage-status.py reads this to post the Gitea commit status,
    mirroring how projdash consumes pytest-cov's coverage.json totals."""
    measured = [r for r in results if r.total > 0]
    cum_pct, cum_cov, cum_tot = (
        cumulative_percent(measured) if measured else (0.0, 0, 0)
    )
    payload = {
        "cumulative_percent": round(cum_pct, 2),
        "cumulative_covered": cum_cov,
        "cumulative_total": cum_tot,
        "measured_impls": len(measured),
        "per_impl": [
            {
                "lang": r.lang,
                "metric": r.metric,
                "percent": round(r.percent, 2),
                "covered": r.covered,
                "total": r.total,
            }
            for r in results
            if r.total > 0
        ],
        "skipped": [{"lang": r.lang, "note": r.note} for r in results if r.total == 0],
    }
    SUMMARY.parent.mkdir(parents=True, exist_ok=True)
    SUMMARY.write_text(json.dumps(payload, indent=2) + "\n")
    print(f"[coverage] wrote {SUMMARY}")


def _conformance_line(results: list[Result]) -> str:
    executed = [r for r in results if r.note == ""]
    total_tests = sum(r.conformance_passed for r in executed)
    if executed:
        if any(not r.conformance_ok for r in executed):
            return f"Conformance:  FAIL ({total_tests} checks across measured impls)"
        if total_tests > 0:
            return f"Conformance:  PASS ({total_tests} checks across measured impls)"
        langs = ", ".join(r.lang for r in executed)
        return f"Conformance:  SKIPPED (0 checks executed; no checks ran for {langs})"

    failed = [
        r.lang
        for r in results
        if r.note.startswith("collection error") or r.conformance_failed > 0
    ]
    skipped = [
        r.lang
        for r in results
        if not (r.note.startswith("collection error") or r.conformance_failed > 0)
    ]
    if failed:
        parts = [f"collection error: {', '.join(failed)}"]
        if skipped:
            parts.append(f"skipped: {', '.join(skipped)}")
        return f"Conformance:  FAIL (0 checks executed; {'; '.join(parts)})"
    if skipped:
        return (
            f"Conformance:  SKIPPED (0 checks executed; skipped: {', '.join(skipped)})"
        )
    return "Conformance:  SKIPPED (0 checks executed; no collectors ran)"


def write_report(results: list[Result]) -> None:
    short, branch = git_describe()
    ts = datetime.now(timezone.utc).isoformat(  # noqa: TID251 - report timestamp
        timespec="seconds"
    )
    measured = [r for r in results if r.total > 0]
    all_100 = bool(measured) and all(r.covered == r.total for r in measured)

    lines: list[str] = []
    lines.append(f"agent-walker test report — {ts}")
    lines.append("=" * 60)
    lines.append("")
    lines.append(
        f"Status:       {'PASS' if all_100 else 'BASELINE'} "
        f"({'100% all impls' if all_100 else 'baseline-gated — Nightly CI rejects regression vs nightly.yml floors'})"
    )
    lines.append(_conformance_line(results))
    if measured:
        cum_pct, cum_cov, cum_tot = cumulative_percent(measured)
        lines.append(
            f"Cumulative:   {cum_pct:.2f}% line/statement coverage "
            f"({cum_cov}/{cum_tot} pooled across {len(measured)} impls)"
        )
    lines.append(f"Git:          {short} ({branch})")
    lines.append(
        f"Target:       100% line/statement coverage in all four implementations"
    )
    lines.append("")
    lines.append("Per-implementation coverage")
    lines.append("-" * 60)
    lines.append(
        f"{'impl':<6} {'metric':<11} {'covered/total':>16} {'cover':>8}   conformance"
    )
    for r in results:
        if r.note and r.total == 0:
            lines.append(f"{r.lang:<6} {'—':<11} {'(skipped)':>16} {'—':>8}   {r.note}")
            continue
        conf = "PASS" if r.conformance_ok else "FAIL"
        lines.append(
            f"{r.lang:<6} {r.metric:<11} {f'{r.covered}/{r.total}':>16} "
            f"{r.percent:>7.2f}%   {conf} ({r.conformance_passed} ok)"
        )
    lines.append("")
    for r in results:
        if r.total == 0:
            continue
        lines.append(
            f"### {r.lang} — {r.percent:.2f}% ({r.uncovered} {r.metric} uncovered)"
        )
        for name, c, t in r.files:
            pct = 100.0 * c / t if t else 0.0
            flag = "" if c == t else f"   <-- {t - c} uncovered"
            lines.append(f"    {name:<22} {c:>5}/{t:<5} {pct:6.2f}%{flag}")
        lines.append("")
    lines.append("Regenerate: `python shared/coverage.py`  (see CLAUDE.md)")
    lines.append("")
    REPORT.write_text("\n".join(lines))
    print(f"\n[coverage] wrote {REPORT}")
    write_summary_json(results)
