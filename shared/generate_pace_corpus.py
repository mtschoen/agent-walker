"""Synthesize the pace-hourly conformance corpus and compute expected outputs.

Run from anywhere; writes `shared/corpus/pace_hourly/<scenario>/` relative to
this file. Re-run any time the scenarios or pricing change. Output is
deterministic: JSON is written with sorted keys and LF newlines, and file
mtimes the prune cares about are pinned with os.utime.

Each scenario directory holds:
- `root/` (and `root2/` for multi-root): the transcript tree passed as
  `{root}` / `{root2}`. A scenario without `root/` runs against an empty
  directory the conformance check creates.
- `expected.json`: `{"args": [...], "exit": 0, "hourly": [...], "buckets": N}`
  or `{"args": [...], "exit": 2}`. `args` are the flags after `pace-hourly`
  (conformance appends `--no-config`). Optional keys:
  - `{archive}` in `args` stands for the scenario's `archive/` directory,
    a compressed archive root of `<host>/<slug>/<session>.jsonl.zst` files.
  - `source_tree`: corpus-relative directory used as `{root}` instead of the
    scenario's own `root/` (the `antigravity` scenario reuses fixture 21).
  - `aged_files`: paths relative to `{root}` whose mtime conformance re-pins
    to 30 days before `--win-start` at run time, because git checkout resets
    mtimes.
  - `stderr_contains`: for exit 2, a token the stderr diagnostic must carry.
  - `nonzero` plus `buckets` in place of a dense `hourly` list: `{index:
    value}` for every non-zero bucket (used by `long_window` to keep a
    87,601-entry list out of git).

The expected values come from `reference_walk` below, an independent Python
walk over the files this script wrote, following SPEC.md "pace-hourly".

Over 500 lines on purpose: one scenario builder per SPEC rule plus the
reference walk, kept together so the walk and the fixtures cannot drift.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from pricing_model import (
    antigravity_selected_model,
    apply_selected_model,
    cost_for,
    normalize_antigravity,
    pool_for_model,
)

ROOT = Path(__file__).resolve().parent
CORPUS = ROOT / "corpus"
PACE_CORPUS = CORPUS / "pace_hourly"

NOW = 1_780_000_000
WIN_START = NOW - 3 * 3600  # four buckets
AGED_SECONDS = 30 * 86400
SOURCE_TREE_KEY = "source_tree"

OPUS_55 = "claude-opus-5-5"
HAIKU_45 = "claude-haiku-4-5"
SONNET_46 = "claude-sonnet-4-6"


def iso_milliseconds(unix: float) -> str:
    """ISO 8601 UTC with millisecond precision, rounded to the nearest ms."""
    whole_milliseconds = round(unix * 1000)
    moment = datetime.fromtimestamp(whole_milliseconds // 1000, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + f".{whole_milliseconds % 1000:03d}Z"


def parse_iso(text) -> float | None:
    """Parse the `YYYY-MM-DDTHH:MM:SS(.fff)Z` shape this generator writes."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def usage_for(step: int) -> dict:
    """Distinct per-turn token counts so every priced turn is a distinct sum."""
    return {
        "input_tokens": 100_000 * step,
        "cache_read_input_tokens": 50_000 * step,
        "cache_creation_input_tokens": 10_000 * step,
        "output_tokens": 20_000 * step,
    }


def claude_line(
    unix: float | None, model: str | None, message_id: str | None, step: int
) -> dict:
    message: dict = {"role": "assistant", "usage": usage_for(step)}
    if message_id is not None:
        message["id"] = message_id
    if model is not None:
        message["model"] = model
    line: dict = {"type": "assistant", "message": message}
    if unix is not None:
        line["timestamp"] = iso_milliseconds(unix)
    return line


def planner_line(unix: float, model: str | None, step_index, step: int) -> dict:
    line: dict = {
        "type": "PLANNER_RESPONSE",
        "created_at": iso_milliseconds(unix),
        "input_tokens": 100_000 * step,
        "cache_read_tokens": 50_000 * step,
        "cache_creation_tokens": 10_000 * step,
        "output_tokens": 20_000 * step,
    }
    if step_index is not None:
        line["step_index"] = step_index
    if model is not None:
        line["model"] = model
    return line


ZSTD_LEVEL = 10  # the level replica compresses archives at


def write_lines_zst(path: Path, lines: list[dict]) -> None:
    import zstandard

    text = "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines)
    path.parent.mkdir(parents=True, exist_ok=True)
    compressor = zstandard.ZstdCompressor(level=ZSTD_LEVEL)
    path.write_bytes(compressor.compress(text.encode("utf-8")))


def compact(line: dict) -> str:
    return json.dumps(line, separators=(",", ":"))


def write_lines(
    path: Path, lines: list[dict | str | bytes], final_newline: bool = True
) -> None:
    """Dicts are written as compact JSON, strings verbatim and bytes as-is
    (invalid UTF-8). With `final_newline=False` the last line is left
    unterminated, as in a transcript cut off mid-write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = [
        line
        if isinstance(line, bytes)
        else (line if isinstance(line, str) else compact(line)).encode("utf-8")
        for line in lines
    ]
    data = b"\n".join(encoded) + (b"\n" if final_newline and encoded else b"")
    path.write_bytes(data)


def antigravity_path(root: Path, brain_id: str) -> Path:
    return root / brain_id / ".system_generated" / "logs" / "transcript.jsonl"


# ---------------------------------------------------------------- reference


def discover(root: Path) -> list[tuple[tuple, Path]]:
    """(session key, path) pairs in a layout root, in a stable order."""
    found: list[tuple[tuple, Path]] = []
    if not root.is_dir():
        return found
    for directory in sorted(path for path in root.iterdir() if path.is_dir()):
        transcript = antigravity_path(root, directory.name)
        if transcript.is_file():
            found.append((("antigravity", directory.name), transcript))
        for parent in sorted(directory.glob("*.jsonl")):
            found.append(((directory.name, parent.stem), parent))
        # A subagent needs no parent beside it: the parent may come from
        # another root (SPEC "Discovery").
        for agent in sorted(directory.glob("*/subagents/agent-*.jsonl")):
            session_id = agent.parent.parent.name
            found.append(
                ((directory.name, session_id, agent.stem[len("agent-") :]), agent)
            )
    return found


def walk_order(found: tuple[tuple, Path]) -> tuple[int, bytes]:
    """SPEC "Dedup scope": the parent (or Antigravity transcript) first, then
    subagents in ascending byte order of their logical file name."""
    key, path = found
    if len(key) == 2:
        return 0, b""
    return 1, path.name.removesuffix(".zst").encode("utf-8")


def reject_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def read_entries(path: Path):
    """SPEC "Line-level" rule 1: each line that is valid UTF-8 and exactly one
    JSON value (only JSON whitespace around it); every other line is skipped.
    UnicodeDecodeError and JSONDecodeError are both ValueErrors."""
    for raw in path.read_bytes().split(b"\n"):
        try:
            yield json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
        except ValueError:
            continue


def as_turn(entry: dict) -> tuple[dict, bool] | None:
    """(normalized turn, is_antigravity), or None when it is not a turn."""
    if not isinstance(entry, dict):
        return None
    if entry.get("type") == "PLANNER_RESPONSE":
        return normalize_antigravity(entry), True
    message = entry.get("message")
    if isinstance(message, dict) and message.get("role") == "assistant":
        return {"timestamp": entry.get("timestamp"), "message": message}, False
    return None


def reference_walk(
    roots: list[Path],
    win_start: float,
    now: float,
    pool: str,
    aged_paths: set[Path],
) -> list[float]:
    buckets = max(1, math.floor((now - win_start) / 3600) + 1)
    hourly = [0.0] * buckets
    claimed: set[tuple] = set()
    selected: list[tuple[tuple, Path]] = []
    for root in roots:
        for key, path in discover(root):
            if path in aged_paths:  # mtime prune runs before the key claim
                continue
            session_key = key
            if session_key in claimed:
                continue
            claimed.add(session_key)
            selected.append((key, path))

    # A group may hold files kept from different roots; its walk order
    # depends on file names alone.
    groups: dict[tuple, list[tuple[tuple, Path]]] = {}
    for key, path in selected:
        groups.setdefault(key[:2], []).append((key, path))
    ordered = [
        found for files in groups.values() for found in sorted(files, key=walk_order)
    ]

    seen_by_group: dict[tuple, set[str]] = {}
    for key, path in ordered:
        group = key[:2]
        seen = seen_by_group.setdefault(group, set())
        carried_model = ""
        selected_model = ""
        for entry in read_entries(path):
            selected_model = antigravity_selected_model(entry) or selected_model
            parsed = as_turn(entry)
            if parsed is None:
                continue
            turn, is_antigravity = parsed
            if is_antigravity:
                apply_selected_model(turn, selected_model)
            message = turn["message"]
            message_id = message.get("id")
            if message_id is not None and message_id in seen:
                continue
            timestamp = parse_iso(turn["timestamp"])
            if timestamp is None or timestamp < win_start:
                continue
            if message_id is not None:
                seen.add(message_id)
            model = message.get("model") or carried_model
            if message.get("model"):
                carried_model = message["model"]
            if pool and not (is_antigravity and pool_for_model(model) == pool):
                continue
            index = math.floor((timestamp - win_start) / 3600)
            if 0 <= index < buckets and message.get("usage") is not None:
                hourly[index] += cost_for(message["usage"], model)
    return [round(value, 6) for value in hourly]


# ---------------------------------------------------------------- scenarios


class Scenario:
    def __init__(self, name: str, win_start: float = WIN_START, now: float = NOW):
        self.name = name
        self.win_start = win_start
        self.now = now
        self.directory = PACE_CORPUS / name
        self.args = ["--win-start", repr_number(win_start), "--now", repr_number(now)]
        self.args += ["--projects-root", "{root}"]
        self.aged: list[str] = []
        self.source_tree: str | None = None
        self.has_second_root = False
        self.pool = ""
        self.mirror = Path(tempfile.mkdtemp(prefix="pace-archive-mirror-"))
        self.exit_code = 0
        self.stderr_contains = ""

    @property
    def root(self) -> Path:
        return self.directory / "root"

    @property
    def second_root(self) -> Path:
        return self.directory / "root2"

    @property
    def archive_root(self) -> Path:
        return self.directory / "archive"

    def write_archive(self, relative: str, lines: list[dict]) -> None:
        """Write `<host>/<slug>/<session>.jsonl.zst` under archive/ and a
        plain mirror the reference walk reads in its place."""
        write_lines_zst(self.archive_root / (relative + ".zst"), lines)
        write_lines(self.mirror / relative, lines)

    def mirror_roots(self) -> list[Path]:
        """One layout root per host directory, as an archive root expands."""
        return sorted(path for path in self.mirror.iterdir() if path.is_dir())

    def add_flags(self, *flags: str) -> None:
        self.args += list(flags)

    def write(
        self,
        relative: str,
        lines: list,
        root: Path | None = None,
        final_newline: bool = True,
    ):
        write_lines((root or self.root) / relative, lines, final_newline)

    def finish(self) -> None:
        expected: dict = {"args": self.args, "exit": self.exit_code}
        if self.exit_code == 0:
            roots = (
                [self.directory.parent.parent / self.source_tree]
                if (self.source_tree)
                else [self.root]
            )
            if self.has_second_root:
                roots.append(self.second_root)
            roots += self.mirror_roots()
            aged_paths = {roots[0] / relative for relative in self.aged}
            hourly = reference_walk(
                roots, self.win_start, self.now, self.pool, aged_paths
            )
            expected["buckets"] = len(hourly)
            if len(hourly) > 10_000:
                expected["nonzero"] = {
                    str(index): value for index, value in enumerate(hourly) if value
                }
            else:
                expected["hourly"] = hourly
        if self.stderr_contains:
            expected["stderr_contains"] = self.stderr_contains
        if self.source_tree:
            expected[SOURCE_TREE_KEY] = self.source_tree
        if self.aged:
            expected["aged_files"] = self.aged
        self.directory.mkdir(parents=True, exist_ok=True)
        for relative in self.aged:
            os.utime(
                self.root / relative,
                (self.win_start - AGED_SECONDS, self.win_start - AGED_SECONDS),
            )
        shutil.rmtree(self.mirror)
        text = json.dumps(expected, indent=2, sort_keys=True) + "\n"
        with open(
            self.directory / "expected.json", "w", encoding="utf-8", newline="\n"
        ) as handle:
            handle.write(text)


def repr_number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def scenario_bucket_edges() -> Scenario:
    scenario = Scenario("bucket_edges")
    start = scenario.win_start
    # now + 1 still lands in the last bucket and counts (only the bucket
    # index is range-checked); now + 3600 is past the last bucket and drops.
    span = scenario.now - start
    offsets = [-1, 0, 3599.999, 3600, span, span + 1, span + 3600]
    lines = [
        claude_line(start + offset, SONNET_46, f"edge-{index}", index + 1)
        for index, offset in enumerate(offsets)
    ]
    scenario.write("proj/edges.jsonl", lines)
    return scenario


def scenario_single_bucket() -> Scenario:
    scenario = Scenario("single_bucket", win_start=NOW - 10)
    scenario.write("proj/one.jsonl", [claude_line(NOW - 5, SONNET_46, "single", 1)])
    return scenario


def scenario_now_before_window() -> Scenario:
    scenario = Scenario("now_before_window", win_start=NOW, now=NOW - 100)
    # One hour past the start: past the single bucket, so it is dropped.
    scenario.write("proj/late.jsonl", [claude_line(NOW + 3600, SONNET_46, "late", 1)])
    return scenario


def scenario_long_window() -> Scenario:
    scenario = Scenario("long_window", win_start=NOW - 315_360_000)
    scenario.write(
        "proj/long.jsonl",
        [
            claude_line(NOW - 3600, SONNET_46, "long-1", 1),
            claude_line(NOW, SONNET_46, "long-2", 2),
        ],
    )
    return scenario


def scenario_fractional_start() -> Scenario:
    start = 1_779_989_200.5
    scenario = Scenario("fractional_start", win_start=start)
    scenario.write(
        "proj/fraction.jsonl",
        [
            claude_line(start + 3599.9, SONNET_46, "frac-1", 1),
            claude_line(start + 3600.1, SONNET_46, "frac-2", 2),
        ],
    )
    return scenario


def scenario_subagent_dedup() -> Scenario:
    scenario = Scenario("subagent_dedup")
    start = scenario.win_start
    shared_line = claude_line(start + 100, SONNET_46, "shared-id", 3)
    scenario.write("proj/sess1.jsonl", [shared_line])
    scenario.write(
        "proj/sess1/subagents/agent-x.jsonl",
        [shared_line, claude_line(start + 3700, SONNET_46, "subagent-only", 1)],
    )
    return scenario


def scenario_id_not_poisoned() -> Scenario:
    scenario = Scenario("id_not_poisoned")
    start = scenario.win_start
    scenario.write(
        "proj/poison.jsonl",
        [
            claude_line(None, SONNET_46, "same-id", 2),
            claude_line(start - 600, SONNET_46, "same-id", 2),
            claude_line(start + 7300, SONNET_46, "same-id", 2),
        ],
    )
    return scenario


def scenario_model_carry() -> Scenario:
    scenario = Scenario("model_carry")
    start = scenario.win_start
    scenario.write(
        "proj/carry.jsonl",
        [
            claude_line(start + 100, OPUS_55, "carry-1", 1),
            claude_line(start - 3600, HAIKU_45, "carry-2", 1),
            claude_line(start + 3700, None, "carry-3", 2),
        ],
    )
    return scenario


def scenario_antigravity() -> Scenario:
    now = 1_778_414_400  # fixture 21 is anchored at generate_corpus.NOW_UNIX
    scenario = Scenario("antigravity", win_start=now - 6 * 3600, now=now)
    scenario.source_tree = "21-antigravity"
    return scenario


def scenario_antigravity_step_edges() -> Scenario:
    scenario = Scenario("antigravity_step_edges")
    start = scenario.win_start
    scenario.write(
        "brain-edges/.system_generated/logs/transcript.jsonl",
        [
            planner_line(start + 10, "carbon", 0, 1),
            planner_line(start + 20, "carbon", 0, 2),
            planner_line(start + 3700, "carbon", "7", 1),
            planner_line(start + 3800, "carbon", "7", 2),
            # u64::MAX renders as an id, so the second copy is a duplicate.
            planner_line(start + 7300, "carbon", 18446744073709551615, 3),
            planner_line(start + 7400, "carbon", 18446744073709551615, 4),
            # Past 64 bits, a float and null give no id: both copies count.
            planner_line(start + 7500, "carbon", 99999999999999999999, 1),
            planner_line(start + 7600, "carbon", 99999999999999999999, 2),
            planner_line(start + 10900, "carbon", 7.5, 1),
            planner_line(start + 11000, "carbon", 7.5, 2),
            null_step_line(start + 11100, 1),
            null_step_line(start + 11200, 2),
        ],
    )
    return scenario


def null_step_line(unix: float, step: int) -> dict:
    line = planner_line(unix, "carbon", None, step)
    line["step_index"] = None
    return line


def scenario_antigravity_no_model() -> Scenario:
    """A planner line with no model and nothing to carry prices at the
    default row; a later model-less line carries the earlier "carbon"."""
    scenario = Scenario("antigravity_no_model")
    start = scenario.win_start
    scenario.write(
        "brain-nomodel/.system_generated/logs/transcript.jsonl",
        [
            planner_line(start + 100, None, 1, 1),
            planner_line(start + 3700, "carbon", 2, 1),
            planner_line(start + 7300, None, 3, 1),
        ],
    )
    return scenario


def scenario_antigravity_no_model_pool() -> Scenario:
    """Under --pool gemini, the model-less line with nothing to carry maps to
    no pool; the carried "carbon" line still counts."""
    scenario = Scenario("antigravity_no_model_pool")
    scenario.source_tree = "pace_hourly/antigravity_no_model/root"
    scenario.add_flags("--pool", "gemini")
    scenario.pool = "gemini"
    return scenario


def scenario_walk_order_parent_first() -> Scenario:
    """SPEC "Dedup scope": the parent is walked before its subagent. The two
    copies of "wo-shared" differ in usage and land in different buckets."""
    scenario = Scenario("walk_order_parent_first")
    start = scenario.win_start
    scenario.write(
        "proj/sess/subagents/agent-x.jsonl",
        [claude_line(start + 100, SONNET_46, "wo-shared", 2)],
    )
    scenario.write(
        "proj/sess.jsonl", [claude_line(start + 3700, SONNET_46, "wo-shared", 1)]
    )
    return scenario


def scenario_walk_order_subagent_names() -> Scenario:
    """Subagents walk in ascending byte order of file name: "agent-B" before
    "agent-a", the opposite of a case-insensitive directory listing."""
    scenario = Scenario("walk_order_subagent_names")
    start = scenario.win_start
    scenario.write("proj/sess.jsonl", [claude_line(start + 7300, SONNET_46, "p", 1)])
    scenario.write(
        "proj/sess/subagents/agent-a.jsonl",
        [claude_line(start + 100, SONNET_46, "wo-sub", 3)],
    )
    scenario.write(
        "proj/sess/subagents/agent-B.jsonl",
        [claude_line(start + 3700, SONNET_46, "wo-sub", 1)],
    )
    return scenario


def scenario_walk_order_across_roots() -> Scenario:
    """One group whose subagent comes from the primary root and whose parent
    comes from the extra root: the parent still walks first, and the turn only
    the parentless subagent holds still counts."""
    scenario = Scenario("walk_order_across_roots")
    start = scenario.win_start
    scenario.add_flags("--extra-projects-root", "{root2}")
    scenario.has_second_root = True
    scenario.write(
        "proj/sess/subagents/agent-x.jsonl",
        [
            claude_line(start + 100, SONNET_46, "wo-roots", 2),
            claude_line(start + 7300, SONNET_46, "wo-roots-subagent", 1),
        ],
    )
    scenario.write(
        "proj/sess.jsonl",
        [claude_line(start + 3700, SONNET_46, "wo-roots", 1)],
        root=scenario.second_root,
    )
    return scenario


INVALID_UTF8_MARKER = "INVALID-UTF8-MARKER"


def line_shape_scenario(name: str, message_id: str, malformed) -> Scenario:
    """`malformed(line)` turns a complete in-window turn into a line the SPEC
    skips (bucket 0); the valid copy of the same id after it (bucket 1) must
    count, so the skipped line claimed nothing."""
    scenario = Scenario(name)
    start = scenario.win_start
    bad = claude_line(start + 100, SONNET_46, message_id, 3)
    good = claude_line(start + 3700, SONNET_46, message_id, 1)
    scenario.write("proj/shape.jsonl", [malformed(bad), good])
    return scenario


def with_invalid_utf8(line: dict) -> bytes:
    """`line` with a top-level string holding a lone 0xE9 byte."""
    text = compact({"cwd": INVALID_UTF8_MARKER, **line})
    return text.encode("utf-8").replace(INVALID_UTF8_MARKER.encode(), b"caf\xe9")


def truncated_line(unix: float, message_id: str) -> str:
    """A turn cut off before the root's closing brace. "message" is moved
    last, so every field the turn needs precedes the cut."""
    line = claude_line(unix, SONNET_46, message_id, 3)
    line["message"] = line.pop("message")
    text = compact(line)
    assert text.endswith('"}}')  # the model string, message, then the root
    return text[:-1]


def scenario_line_truncated() -> Scenario:
    """A final line cut before its closing brace, with every field it needs
    before the cut, is skipped. The parent's cut line has an id of its own;
    agent-x's cut copy of "ls-cut" must not claim the id, so agent-y's valid
    copy (walked after it) counts."""
    scenario = Scenario("line_truncated")
    start = scenario.win_start
    scenario.write(
        "proj/sess.jsonl",
        [
            claude_line(start + 7300, SONNET_46, "ls-good", 1),
            truncated_line(start + 100, "ls-alone"),
        ],
        final_newline=False,
    )
    scenario.write(
        "proj/sess/subagents/agent-x.jsonl",
        [truncated_line(start + 100, "ls-cut")],
        final_newline=False,
    )
    scenario.write(
        "proj/sess/subagents/agent-y.jsonl",
        [claude_line(start + 3700, SONNET_46, "ls-cut", 1)],
    )
    return scenario


def scenario_case_sensitive_keys() -> Scenario:
    """Case-variant keys are unknown keys: these lines add nothing, and a
    message holding "model" and "Model" prices by "model" (Opus 5.5)."""
    scenario = Scenario("case_sensitive_keys")
    start = scenario.win_start
    message_variant = claude_line(start + 100, SONNET_46, "ck-message", 3)
    message_variant["Message"] = message_variant.pop("message")
    usage_variant = claude_line(start + 100, SONNET_46, "ck-usage", 3)
    usage_variant["message"]["Usage"] = usage_variant["message"].pop("usage")
    tokens_variant = claude_line(start + 100, SONNET_46, "ck-tokens", 3)
    tokens_variant["message"]["usage"] = {"INPUT_TOKENS": 1_000_000}
    timestamp_variant = claude_line(start + 100, SONNET_46, "ck-timestamp", 3)
    timestamp_variant["TIMESTAMP"] = timestamp_variant.pop("timestamp")
    planner_variant = planner_line(start + 100, "carbon", 1, 3)
    planner_variant["Type"] = planner_variant.pop("type")
    both_models = claude_line(start + 3700, OPUS_55, "ck-model", 1)
    both_models["message"]["Model"] = "x"
    scenario.write(
        "proj/keys.jsonl",
        [
            message_variant,
            usage_variant,
            tokens_variant,
            timestamp_variant,
            planner_variant,
            both_models,
        ],
    )
    return scenario


def scenario_win_start_zero() -> Scenario:
    scenario = Scenario("win_start_zero", win_start=0, now=7200)
    scenario.write("proj/early.jsonl", [claude_line(3700, SONNET_46, "z-1", 1)])
    return scenario


def scenario_win_start_underflow() -> Scenario:
    """`--win-start 1e-400` underflows to 0 and is accepted as 0: the same
    buckets as win_start_zero."""
    scenario = Scenario("win_start_underflow", win_start=0, now=7200)
    scenario.source_tree = "pace_hourly/win_start_zero/root"
    scenario.args[scenario.args.index("--win-start") + 1] = "1e-400"
    return scenario


def scenario_window_max_buckets() -> Scenario:
    """Exactly 1,000,000 buckets is the largest window that is not an error."""
    return Scenario("window_max_buckets", win_start=0, now=999_999 * 3600)


def write_pool_tree(scenario: Scenario) -> None:
    start = scenario.win_start
    scenario.write("proj/claude.jsonl", [claude_line(start + 100, SONNET_46, "p-1", 1)])
    scenario.write(
        "brain-pool/.system_generated/logs/transcript.jsonl",
        [
            planner_line(start + 3700, "carbon", 1, 2),
            planner_line(start + 7300, OPUS_55, 2, 3),
            planner_line(start + 10900, "gpt-9", 3, 4),
        ],
    )


def scenario_pool(name: str, pool: str | None) -> Scenario:
    scenario = Scenario(name)
    if pool is None:
        write_pool_tree(scenario)
    else:
        scenario.source_tree = "pace_hourly/pool_none/root"
        scenario.add_flags("--pool", pool)
        scenario.pool = pool
    return scenario


def scenario_pool_mixed_case() -> Scenario:
    scenario = Scenario("pool_mixed_case")
    start = scenario.win_start
    scenario.write(
        "brain-case/.system_generated/logs/transcript.jsonl",
        [
            planner_line(start + 100, "Gemini-3-Pro", 1, 1),
            planner_line(start + 3700, "Claude-Opus-5-5", 2, 2),
        ],
    )
    scenario.add_flags("--pool", "gemini")
    scenario.pool = "gemini"
    return scenario


def settings_change(unix: float, previous: str, target: str) -> dict:
    return {
        "type": "USER_INPUT",
        "created_at": iso_milliseconds(unix),
        "content": "<USER_SETTINGS_CHANGE>\nThe user changed setting "
        f"`Model Selection` from {previous} to {target}. No need to comment."
        "\n</USER_SETTINGS_CHANGE>",
    }


def write_settings_model_tree(scenario: Scenario) -> None:
    start = scenario.win_start
    # Before the window, with the angle brackets written as JSON escapes.
    first = compact(
        settings_change(start - 100, "None", "Gemini 4 Hydrogen (Medium)")
    ).replace("<", "\\u003c").replace(">", "\\u003e")
    no_notice = settings_change(start + 300, "None", "Gemini 4 Carbon (High)")
    no_notice["content"] = no_notice["content"].replace("<USER_", "<OTHER_")
    scenario.write(
        "brain-selected/.system_generated/logs/transcript.jsonl",
        [
            first,
            no_notice,
            planner_line(start + 100, None, 1, 1),
            planner_line(start + 3700, "gemini-4-neon-medium", 2, 2),
            # The selection, not the carried neon, prices this one.
            planner_line(start + 7300, None, 3, 3),
            settings_change(start + 7400, "Gemini 4 Hydrogen (Medium)", "None"),
            planner_line(start + 10900, "", 4, 4),
            settings_change(start + 11000, "x", "Claude Opus 5.5 (High)"),
            planner_line(start + 14500, None, 5, 5),
        ],
    )
    # No settings change: nothing attributes this turn to a pool.
    scenario.write(
        "brain-unselected/.system_generated/logs/transcript.jsonl",
        [
            {"type": "USER_INPUT", "content": "hello"},
            planner_line(start + 18100, None, 1, 6),
        ],
    )


def scenario_settings_model(name: str, pool: str | None) -> Scenario:
    scenario = Scenario(name, now=WIN_START + 6 * 3600)
    if pool is None:
        write_settings_model_tree(scenario)
    else:
        scenario.source_tree = "pace_hourly/antigravity_settings_model/root"
        scenario.add_flags("--pool", pool)
        scenario.pool = pool
    return scenario


def scenario_usage_error(
    name: str, extra: list[str], drop_win_start: bool, stderr_token: str
):
    scenario = Scenario(name)
    if drop_win_start:
        scenario.args = ["--now", repr_number(NOW), "--projects-root", "{root}"]
    scenario.add_flags(*extra)
    scenario.exit_code = 2
    scenario.stderr_contains = stderr_token
    return scenario


def scenario_multi_root() -> Scenario:
    scenario = Scenario("multi_root")
    start = scenario.win_start
    scenario.add_flags("--extra-projects-root", "{root2}")
    scenario.has_second_root = True
    scenario.write("proj-a/one.jsonl", [claude_line(start + 100, SONNET_46, "m-1", 1)])
    scenario.write(
        "proj-b/two.jsonl",
        [claude_line(start + 3700, SONNET_46, "m-2", 2)],
        root=scenario.second_root,
    )
    return scenario


def scenario_archive_root() -> Scenario:
    """A compressed archive root adds sessions the live root lacks, and a
    live session shadows the archived copy of the same (slug, session)."""
    scenario = Scenario("archive_root")
    start = scenario.win_start
    scenario.add_flags("--archive-root", "{archive}")
    scenario.write("proj/one.jsonl", [claude_line(start + 100, SONNET_46, "a-1", 1)])
    scenario.write_archive(
        "chonkers/proj-b/two.jsonl",
        [claude_line(start + 3700, SONNET_46, "a-2", 2)],
    )
    scenario.write_archive(
        "chonkers/proj/one.jsonl",
        [claude_line(start + 7300, SONNET_46, "a-3", 3)],
    )
    return scenario


def scenario_window_too_long() -> Scenario:
    """1,000,001 buckets (one past the limit) is a usage error, not an
    allocation."""
    scenario = Scenario("window_too_long", win_start=0, now=1_000_000 * 3600)
    scenario.exit_code = 2
    scenario.stderr_contains = "window"
    return scenario


def scenario_long_model_ids() -> Scenario:
    """Model ids over 256 bytes: one with no family word (default rate), one
    whose upper-case Opus 5.5 marker sits behind a long prefix."""
    scenario = Scenario("long_model_ids")
    start = scenario.win_start
    scenario.write(
        "proj/long.jsonl",
        [
            claude_line(start + 100, "Unknown-Long-Model-" + "A" * 300, "l-1", 1),
            claude_line(start + 3700, "X" * 280 + "-OPUS-5-5", "l-2", 2),
            claude_line(start + 7300, None, "l-3", 3),
        ],
    )
    return scenario


def scenario_mtime_prune() -> Scenario:
    scenario = Scenario("mtime_prune")
    start = scenario.win_start
    scenario.write("proj/kept.jsonl", [claude_line(start + 100, SONNET_46, "k-1", 1)])
    scenario.write("proj/stale.jsonl", [claude_line(start + 3700, SONNET_46, "k-2", 2)])
    scenario.aged = ["proj/stale.jsonl"]
    return scenario


def scenario_empty_root() -> Scenario:
    return Scenario("empty_root")


def build_scenarios() -> list[Scenario]:
    return [
        scenario_bucket_edges(),
        scenario_single_bucket(),
        scenario_now_before_window(),
        scenario_long_window(),
        scenario_fractional_start(),
        scenario_subagent_dedup(),
        scenario_id_not_poisoned(),
        scenario_model_carry(),
        scenario_antigravity(),
        scenario_antigravity_step_edges(),
        scenario_antigravity_no_model(),
        scenario_antigravity_no_model_pool(),
        scenario_settings_model("antigravity_settings_model", None),
        scenario_settings_model("antigravity_settings_model_gemini", "gemini"),
        scenario_settings_model("antigravity_settings_model_3p", "3p"),
        scenario_walk_order_parent_first(),
        scenario_walk_order_subagent_names(),
        scenario_walk_order_across_roots(),
        line_shape_scenario(
            "line_trailing_word", "ls-word", lambda line: compact(line) + " xyz"
        ),
        line_shape_scenario(
            "line_trailing_brace", "ls-brace", lambda line: compact(line) + "}"
        ),
        line_shape_scenario(
            "line_two_values", "ls-two", lambda line: compact(line) + '{"x":1}'
        ),
        line_shape_scenario("line_invalid_utf8", "ls-utf8", with_invalid_utf8),
        scenario_line_truncated(),
        scenario_case_sensitive_keys(),
        scenario_win_start_zero(),
        scenario_win_start_underflow(),
        scenario_window_max_buckets(),
        scenario_pool("pool_none", None),
        scenario_pool("pool_gemini", "gemini"),
        scenario_pool("pool_3p", "3p"),
        scenario_pool_mixed_case(),
        scenario_usage_error("pool_unknown", ["--pool", "banana"], False, "--pool"),
        scenario_usage_error("missing_win_start", [], True, "--win-start"),
        scenario_multi_root(),
        scenario_mtime_prune(),
        scenario_archive_root(),
        scenario_window_too_long(),
        scenario_long_model_ids(),
        scenario_empty_root(),
    ]


def main() -> None:
    if PACE_CORPUS.exists():
        shutil.rmtree(PACE_CORPUS)
    PACE_CORPUS.mkdir(parents=True)
    # Scenarios write their trees on construction; pool_gemini and pool_3p
    # read pool_none's tree, which build_scenarios creates first.
    scenarios = build_scenarios()
    for scenario in scenarios:
        scenario.finish()
    print(f"wrote {len(scenarios)} pace-hourly scenarios to {PACE_CORPUS}")


if __name__ == "__main__":
    main()
