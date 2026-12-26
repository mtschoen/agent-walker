"""Conformance check: the Antigravity brain folder is a default projects root.

The fixture is built at run time inside a scratch home, so HOME and
USERPROFILE never point at the real one.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Callable

from process_safe import ProcessResult

# conformance.run_walker_process, which carries the harness's hang guard.
Runner = Callable[..., ProcessResult]

NOW = 1778414400.0  # 2026-05-10T12:00:00Z
WINDOW_START = NOW - 3600
# 1M input + 1M output tokens on the hydrogen row (0.50 + 2.50 per MTok).
TURN_COST_USD = 3.0
TOLERANCE = 0.01


def _write_transcript(brain: Path) -> None:
    path = brain / "conversation" / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    turn = {
        "type": "PLANNER_RESPONSE",
        "step_index": 1,
        "created_at": "2026-05-10T11:30:00Z",
        "model": "gemini-4-hydrogen-medium",
        "input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
    }
    path.write_text(json.dumps(turn) + "\n", encoding="utf-8")


def _run(
    run: Runner, binary: Path, home: Path, arguments: list[str]
) -> tuple[list[dict], str]:
    environment = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    command = [str(binary), *arguments, "--now", repr(NOW), "--no-config"]
    result = run(command, text=True, encoding="utf-8", env=environment)
    if result.returncode != 0:
        raise RuntimeError(f"exit {result.returncode}: {result.stderr.strip()}")
    records = [json.loads(line) for line in result.stdout.split("\n") if line.strip()]
    return records, result.stderr.strip()


def _observe(
    run: Runner, binary: Path, home: Path, roots: list[str]
) -> dict[str, object]:
    """What cost, events and pace-hourly count with the given root flags."""
    window = ["--win-start", repr(WINDOW_START)]
    cost, cost_stderr = _run(
        run, binary, home, ["cost", "--period", "3600", *window, *roots]
    )
    events, _ = _run(run, binary, home, ["events", "--period", "3600", *window, *roots])
    pace, pace_stderr = _run(
        run, binary, home, ["pace-hourly", *window, "--pool", "gemini", *roots]
    )
    return {
        "cost_usd": round(cost[-1]["window_usd"], 2),
        "cost_files": cost[-1]["files_walked"],
        "events": len(events),
        "pace_usd": round(sum(pace[-1]["hourly"]), 2),
        "stderr": cost_stderr + pace_stderr,
    }


def _expected(turns: int) -> dict[str, object]:
    return {
        "cost_usd": turns * TURN_COST_USD,
        "cost_files": turns,
        "events": turns,
        "pace_usd": turns * TURN_COST_USD,
        "stderr": "",
    }


def _cases(temporary: Path) -> list[tuple[str, Path, list[str], dict]]:
    home = temporary / "home"
    brain = home / ".gemini" / "antigravity" / "brain"
    _write_transcript(brain)
    empty_home = temporary / "empty-home"
    empty_home.mkdir()
    primary = temporary / "primary"
    primary.mkdir()
    extra = "--extra-projects-root"
    # The second spelling differs from the default root only by a trailing
    # separator, so it must still be walked and counted once.
    twice = [extra, str(brain), extra, str(brain) + os.sep]
    return [
        ("default_flags", home, [], _expected(1)),
        ("also_passed_as_extra", home, twice, _expected(1)),
        ("explicit_primary", home, ["--projects-root", str(primary)], _expected(0)),
        ("missing_folder", empty_home, [], _expected(0)),
    ]


def check(lang: str, binary: Path, run: Runner) -> bool:
    """Default flags reach Antigravity transcripts, once, and only then."""
    all_ok = True
    temporary = Path(tempfile.mkdtemp(prefix="walker-agy-root-"))
    try:
        for label, home, roots, expected in _cases(temporary):
            try:
                got: object = _observe(run, binary, home, roots)
            except RuntimeError as error:
                got = str(error)
            ok = got == expected
            all_ok = all_ok and ok
            verdict = "OK" if ok else "FAIL"
            sys.stdout.write(f"  [{lang:>4s}] antigravity-root:{label:21s} {verdict}\n")
            if not ok:
                sys.stdout.write(f"        got:    {got}\n        target: {expected}\n")
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    return all_ok
