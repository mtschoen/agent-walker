"""Extra perf-corpus roots: zstd archive, Codex sessions, an empty root and a
synthetic home.

Split out of `generate_perf_corpus.py` (which owns the base corpus) so each
file keeps one responsibility. Everything here lands in ONE sibling directory
of the base corpus, `<out>-extra/`, and uses its own seeded RNG streams, so
generating it never perturbs a byte of the base corpus or the dense beacon
root (pinned totals elsewhere depend on those).

Layout under `<out>-extra/`:
    archive/<host>/<slug>/<sid>.jsonl.zst                      (claude-archive)
    archive/<host>/<slug>/<sid>/subagents/agent-<id>.jsonl.zst
    codex/YYYY/MM/DD/rollout-<iso>-<uuid>.jsonl                (codex)
    empty/                                     (spawn-floor projects root)
    home/.claude/walker-roots.json             (tags codex/ as a codex root)

Non-search modes ignore codex roots (SPEC.md "Roots"), and a codex root can
only be named through a tagged config object, so the bench reaches it with
HOME / USERPROFILE pointed at `home/`.

The `.zst` files are written the way `generate_search_corpus.py` writes the
conformance archive fixtures: the Python `zstandard` module at level 10.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ZSTD_LEVEL = 10
ARCHIVE_HOSTS = ("archive-host-a", "archive-host-b")
CODEX_CWDS = tuple(f"/work/codex-project-{index:02d}" for index in range(12))

# emit_session(rng, start, turns, id_prefix, *, with_beacons) -> list[dict]
SessionEmitter = Callable[..., list]


@dataclass(frozen=True)
class CorpusStyle:
    """What the base corpus generator shares with the extra roots: the seed,
    the pinned clock, the Claude session emitter, and the search needle."""

    seed: int
    now_unix: float
    span_seconds: float
    emit_session: SessionEmitter
    words: list
    pattern: str
    hit_rate: float


def _iso(unix: float) -> str:
    return datetime.fromtimestamp(unix, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )


def _encode(lines: list[dict]) -> bytes:
    return "".join(json.dumps(line) + "\n" for line in lines).encode("utf-8")


def write_archive_root(archive_dir: Path, target_bytes: int, style: CorpusStyle):
    """Write a `claude-archive` root of `.jsonl.zst` sessions.

    `target_bytes` bounds the UNCOMPRESSED size, so the walker's parse work
    is comparable to a live root of the same size; inflating is the extra.
    Returns counts for the manifest. A target of zero writes nothing and
    needs no `zstandard` module (`--archive-mb 0`).
    """
    if target_bytes <= 0:
        return {
            "archive_file_count": 0,
            "archive_raw_bytes": 0,
            "archive_compressed_bytes": 0,
        }
    import zstandard

    rng = random.Random(f"perf-archive-{style.seed}")
    compressor = zstandard.ZstdCompressor(level=ZSTD_LEVEL)
    raw_bytes = compressed_bytes = file_count = slug_index = 0
    while raw_bytes < target_bytes:
        slug_dir = (
            archive_dir
            / ARCHIVE_HOSTS[slug_index % len(ARCHIVE_HOSTS)]
            / f"archive-project-{slug_index:03d}"
        )
        for session in range(rng.randint(3, 12)):
            if raw_bytes >= target_bytes:
                break
            sid = f"asid-{slug_index:03d}-{session:03d}"
            turns = max(5, int(rng.lognormvariate(4.2, 0.9)))
            start = style.now_unix - rng.uniform(86400, style.span_seconds)
            files = [(slug_dir / f"{sid}.jsonl.zst", turns, sid)]
            if rng.random() < 0.20:
                agent_turns = max(4, int(rng.lognormvariate(3.6, 0.8)))
                agent_path = slug_dir / sid / "subagents" / f"agent-{sid}-x.jsonl.zst"
                files.append((agent_path, agent_turns, f"{sid}-agent"))
            for path, turn_count, prefix in files:
                raw = _encode(
                    style.emit_session(
                        rng, start, turn_count, prefix, with_beacons=False
                    )
                )
                packed = compressor.compress(raw)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(packed)
                raw_bytes += len(raw)
                compressed_bytes += len(packed)
                file_count += 1
        slug_index += 1
    return {
        "archive_file_count": file_count,
        "archive_raw_bytes": raw_bytes,
        "archive_compressed_bytes": compressed_bytes,
    }


def _codex_text(rng: random.Random, style: CorpusStyle) -> str:
    chosen = [rng.choice(style.words) for _ in range(rng.randint(8, 90))]
    if rng.random() < style.hit_rate:
        chosen.insert(rng.randint(0, len(chosen)), style.pattern)
    return " ".join(chosen)


def _codex_record(ts: float, record_type: str, payload: dict) -> dict:
    return {"timestamp": _iso(ts), "type": record_type, "payload": payload}


def codex_session_lines(
    rng: random.Random, start: float, session_id: str, style: CorpusStyle
) -> list[dict]:
    """One Codex rollout: session_meta, then event_msg and response_item turns."""
    ts = start
    meta = {"session_id": session_id, "cwd": rng.choice(CODEX_CWDS)}
    lines = [_codex_record(ts, "session_meta", meta)]
    for _ in range(max(4, int(rng.lognormvariate(4.0, 0.8)))):
        ts += rng.randint(5, 600)
        text = _codex_text(rng, style)
        roll = rng.random()
        if roll < 0.35:
            role = rng.choice(["user_message", "agent_message"])
            payload = {"type": role, "message": text}
            lines.append(_codex_record(ts, "event_msg", payload))
        elif roll < 0.85:
            role = rng.choice(["user", "assistant"])
            block = "input_text" if role == "user" else "output_text"
            payload = {
                "type": "message",
                "role": role,
                "content": [{"type": block, "text": text}],
            }
            lines.append(_codex_record(ts, "response_item", payload))
        else:  # a record search must skip (token_count is not a message)
            payload = {"type": "token_count", "message": text}
            lines.append(_codex_record(ts, "event_msg", payload))
    return lines


def write_codex_root(codex_dir: Path, target_bytes: int, style: CorpusStyle):
    """Write a Codex sessions root (`YYYY/MM/DD/rollout-<iso>-<uuid>.jsonl`)."""
    rng = random.Random(f"perf-codex-{style.seed}")
    total_bytes = file_count = 0
    while total_bytes < target_bytes:
        start = style.now_unix - rng.uniform(3600, style.span_seconds)
        session_id = str(uuid.UUID(int=rng.getrandbits(128), version=4))
        stamp = datetime.fromtimestamp(start, tz=timezone.utc)
        name = f"rollout-{stamp.strftime('%Y-%m-%dT%H-%M-%S')}-{session_id}.jsonl"
        path = codex_dir / stamp.strftime("%Y/%m/%d") / name
        encoded = _encode(codex_session_lines(rng, start, session_id, style))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encoded)
        total_bytes += len(encoded)
        file_count += 1
    return {"codex_file_count": file_count, "codex_bytes": total_bytes}


def extra_root_paths(extra_dir: Path) -> dict:
    return {
        "extra_root": str(extra_dir),
        "archive_root": str(extra_dir / "archive"),
        "codex_root": str(extra_dir / "codex"),
        "empty_root": str(extra_dir / "empty"),
        "codex_home": str(extra_dir / "home"),
    }


def write_extra_roots(
    extra_dir: Path, style: CorpusStyle, *, archive_bytes: int, codex_bytes: int
) -> dict:
    """Create `extra_dir` (never replacing one) and return the manifest keys describing it.

    With both sizes zero nothing is claimed or written, so an unrelated
    existing `<out>-extra` sibling is left alone; only zero counts return.
    """
    if archive_bytes <= 0 and codex_bytes <= 0:
        keys = write_archive_root(extra_dir / "archive", 0, style)
        keys.update(write_codex_root(extra_dir / "codex", 0, style))
        return keys
    keys = extra_root_paths(extra_dir)
    for key in ("archive_root", "codex_root", "empty_root"):
        Path(keys[key]).mkdir(parents=True)
    config = {"extra_roots": [{"path": keys["codex_root"], "format": "codex"}]}
    config_path = Path(keys["codex_home"]) / ".claude" / "walker-roots.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    keys.update(write_archive_root(Path(keys["archive_root"]), archive_bytes, style))
    keys.update(write_codex_root(Path(keys["codex_root"]), codex_bytes, style))
    return keys


def add_extra_root_arguments(parser: argparse.ArgumentParser) -> None:
    """The generator's size knobs for the extra roots."""
    parser.add_argument(
        "--archive-mb",
        type=float,
        default=0.0,
        help="Uncompressed size of the .jsonl.zst archive root in the sibling "
        "<out>-extra/ directory (default: 0; the board requests 60)",
    )
    parser.add_argument(
        "--codex-mb",
        type=float,
        default=0.0,
        help="Size of the Codex sessions root in <out>-extra/ (default: 0; "
        "the board requests 60)",
    )


def describe_extra_roots(manifest: dict) -> str:
    mebibyte = 1024 * 1024
    return (
        f"Archive root: {manifest['archive_file_count']} .zst files, "
        f"{manifest['archive_raw_bytes'] / mebibyte:.1f} MB raw / "
        f"{manifest['archive_compressed_bytes'] / mebibyte:.1f} MB compressed; "
        f"Codex root: {manifest['codex_file_count']} rollouts, "
        f"{manifest['codex_bytes'] / mebibyte:.1f} MB."
    )
