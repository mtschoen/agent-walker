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

from pricing_model import cost_for, normalize_antigravity, pool_for_model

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


def write_lines(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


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
            subagents = directory / parent.stem / "subagents"
            for agent in sorted(subagents.glob("agent-*.jsonl")):
                found.append(
                    ((directory.name, parent.stem, agent.stem[len("agent-") :]), agent)
                )
    return found


def as_turn(entry: dict) -> tuple[dict, bool] | None:
    """(normalized turn, is_antigravity), or None when it is not a turn."""
    if not isinstance(entry, dict):
        return None
    if entry.get("type") == "PLANNER_RESPONSE":
        step_index = entry.get("step_index")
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

    seen_by_group: dict[tuple, set[str]] = {}
    for key, path in selected:
        group = key[:2]
        seen = seen_by_group.setdefault(group, set())
        carried_model = ""
        for raw in path.read_text(encoding="utf-8").splitlines():
            parsed = as_turn(json.loads(raw))
            if parsed is None:
                continue
            turn, is_antigravity = parsed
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

    def write(self, relative: str, lines: list[dict], root: Path | None = None):
        write_lines((root or self.root) / relative, lines)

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
        ],
    )
    return scenario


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
    """1,000,001 buckets or more is a usage error, not an allocation."""
    scenario = Scenario("window_too_long", win_start=0, now=3_700_000_000)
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
