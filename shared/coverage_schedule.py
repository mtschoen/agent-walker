"""Progress output, phase timing and (optionally concurrent) scheduling for
shared/coverage.py.

Each language collector reports through ``say`` / ``warn`` / ``phase`` instead
of printing directly. When one language runs at a time its lines go straight
to the terminal and are flushed, so a CI log shows progress as it happens.
When languages run concurrently each collector's lines are held in a per-
language buffer and replayed as one block, in the order the languages were
requested, so interleaved output never mixes two builds together; a short
live line announces each language as it finishes.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import TypeVar

Clock = Callable[[], float]
T = TypeVar("T")

_bound = threading.local()


class Output:
    """Where one language collector's lines go."""

    def __init__(self, lang: str, clock: Clock, buffered: bool) -> None:
        self.lang = lang
        self.clock = clock
        self.buffered = buffered
        self.entries: list[tuple[str, str]] = []  # (stream name, line)

    def emit(self, stream_name: str, line: str) -> None:
        if self.buffered:
            self.entries.append((stream_name, line))
        else:
            _write(stream_name, line)

    def replay(self) -> None:
        for stream_name, line in self.entries:
            _write(stream_name, line)
        self.entries.clear()


def _write(stream_name: str, line: str) -> None:
    stream = sys.stderr if stream_name == "stderr" else sys.stdout
    stream.write(line + "\n")
    stream.flush()


def _emit(stream_name: str, line: str) -> None:
    current = getattr(_bound, "output", None)
    if current is None:
        _write(stream_name, line)
    else:
        current.emit(stream_name, line)


def say(line: str) -> None:
    _emit("stdout", line)


def warn(line: str) -> None:
    _emit("stderr", line)


@contextmanager
def phase(label: str) -> Iterator[None]:
    """Report how long the enclosed step took, e.g. ``[coverage] go: build 12.3s``.

    The line is emitted even when the step raises, so a failing build still
    shows where its time went.
    """
    current = getattr(_bound, "output", None)
    clock = current.clock if current is not None else time.monotonic  # noqa: TID251 - phase timer output, printed and never asserted
    prefix = f"{current.lang}: " if current is not None else ""
    started = clock()
    try:
        yield
    finally:
        say(f"[coverage] {prefix}{label} {clock() - started:.1f}s")


def run_collectors(
    names: list[str],
    work: Callable[[str], T],
    *,
    jobs: int,
    clock: Clock = time.monotonic,  # noqa: TID251 - phase timer output, printed and never asserted
) -> list[T]:
    """Run ``work(name)`` for every name and return results in ``names`` order.

    ``jobs`` is the worker bound. With one effective worker, output is live.
    In concurrent runs, an exception from ``work`` is raised after every block
    of output has been replayed.
    """
    workers = max(1, min(jobs, len(names)))
    outputs = {name: Output(name, clock, buffered=workers > 1) for name in names}
    finish_lock = threading.Lock()

    def run_one(name: str) -> T:
        output = outputs[name]
        _bound.output = output
        started = clock()
        try:
            return work(name)
        finally:
            elapsed = clock() - started
            say(f"[coverage] {name}: total {elapsed:.1f}s")
            _bound.output = None
            if output.buffered:
                with finish_lock:
                    _write("stdout", f"[coverage] {name}: finished in {elapsed:.1f}s")

    if workers == 1:
        return [run_one(name) for name in names]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_one, name) for name in names]
        results: list[T] = []
        first_error: BaseException | None = None
        for name, future in zip(names, futures):
            error = future.exception()
            outputs[name].replay()
            if error is not None and first_error is None:
                first_error = error
            elif error is None:
                results.append(future.result())
    if first_error is not None:
        raise first_error
    return results
