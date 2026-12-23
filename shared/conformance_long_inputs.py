"""Conformance check: line length and path length do not limit search or beacons.

The fixtures are built at run time because a multi-megabyte line does not
belong in the corpus and a path past 260 characters cannot be checked out on
every Windows host.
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

# Longer than the 4 MiB line cap a fixed-size line scanner is usually given.
LONG_LINE_BYTES = 5 * 1024 * 1024
# Windows refuses un-prefixed paths of 260 characters or more.
LONG_DIRECTORY_NAMES = tuple(letter * 60 for letter in "abcde")
NOW = 1778414400.0  # 2026-05-10T12:00:00Z
NEEDLE = "needle-after-the-long-input"
SESSION = "session"


def _record(role: str, clock: str, content: object) -> str:
    message: dict[str, object] = {"role": role, "content": content}
    return json.dumps(
        {"type": role, "timestamp": f"2026-05-10T{clock}.000Z", "message": message}
    )


def _beacon(clock: str, kind: str, eta_seconds: int) -> str:
    body = json.dumps({"kind": kind, "eta_seconds": eta_seconds, "summary": NEEDLE})
    text = f"<progress-beacon>{body}</progress-beacon>"
    return _record("assistant", clock, [{"type": "text", "text": text}])


def _lifecycle() -> list[str]:
    return [_beacon("11:40:00", "begin", 600), _beacon("11:50:00", "end", 0)]


def _extended(path: Path) -> str:
    """`path` in the form Windows accepts past 260 characters."""
    return f"\\\\?\\{path.resolve()}" if os.name == "nt" else str(path)


def _write(path: Path, lines: list[str]) -> None:
    os.makedirs(_extended(path.parent), exist_ok=True)
    with open(_extended(path), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")


def _run(run: Runner, command: list[str], root: Path) -> list[dict]:
    command = [*command, "--projects-root", str(root), "--no-config"]
    result = run(command, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise RuntimeError(f"exit {result.returncode}: {result.stderr.strip()}")
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def _observe(run: Runner, binary: Path, root: Path) -> dict[str, object]:
    """What search and both beacon modes find in one projects root."""
    walker = str(binary)
    now = ["--now", repr(NOW)]
    search = _run(run, [walker, "search", NEEDLE, "--format", "jsonl", *now], root)
    latest = _run(run, [walker, "beacons-latest", "--session-id", SESSION, *now], root)
    period = ["--period", "604800", "--win-start", "0"]
    history = _run(run, [walker, "beacons-history", *period, *now], root)
    beacon = latest[-1].get("beacon") or {}
    return {
        "search_hits": sum(record.get("type") == "hit" for record in search),
        "latest_kind": beacon.get("kind"),
        "history_pairs": history[-1].get("n_pairs"),
    }


def _long_line_root(temporary: Path) -> Path:
    """Two plain parents for one session id, so beacons-latest must read whole
    files instead of taking its tail fast path."""
    root = temporary / "long-line"
    filler = _record("user", "11:30:00", "A" * LONG_LINE_BYTES)
    after = _record("user", "11:31:00", NEEDLE)
    _write(root / "first" / f"{SESSION}.jsonl", [filler, after, *_lifecycle()])
    _write(root / "second" / f"{SESSION}.jsonl", [filler])
    return root


def _long_path_root(temporary: Path) -> Path:
    root = temporary.joinpath("long-path", *LONG_DIRECTORY_NAMES)
    after = _record("user", "11:31:00", NEEDLE)
    _write(root / "slug" / f"{SESSION}.jsonl", [after, *_lifecycle()])
    return root


def check(lang: str, binary: Path, run: Runner) -> bool:
    """Search and both beacon modes read past long lines and long paths."""
    # The search hits are the plain user line and the two beacon turns.
    expected = {"search_hits": 3, "latest_kind": "end", "history_pairs": 1}
    all_ok = True
    temporary = Path(tempfile.mkdtemp(prefix="walker-long-inputs-"))
    try:
        for label, build in (
            ("long_line", _long_line_root),
            ("long_path", _long_path_root),
        ):
            try:
                got: object = _observe(run, binary, build(temporary))
            except RuntimeError as error:
                got = str(error)
            ok = got == expected
            all_ok = all_ok and ok
            verdict = "OK" if ok else "FAIL"
            sys.stdout.write(f"  [{lang:>4s}] long-inputs:{label:26s} {verdict}\n")
            if not ok:
                sys.stdout.write(f"        got:    {got}\n        target: {expected}\n")
    finally:
        shutil.rmtree(_extended(temporary), ignore_errors=True)
    return all_ok
