"""Synthesize the events conformance corpus and compute expected outputs in one pass.

Run from anywhere; writes to `shared/corpus/events/`,
`shared/corpus/events/expected_events.json` and
`shared/corpus/events_archive/` relative to this file. Requires the Python
`zstandard` package to compress `.jsonl.zst` archive fixtures. Re-run any
time the fixtures or pricing change.

Each fixture is a JSONL file (or directory of files) under
`shared/corpus/events/<NN>-<name>/`. The expected output lists the per-turn
records the `events` subcommand must emit for each fixture.
Languages must reproduce these values to within $0.01 per turn.
"""

from __future__ import annotations

import importlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from generate_corpus import price_row_cases, settings_change, write_jsonl_zst
from pricing_model import (
    WEB_SEARCH_COST_USD,
    apply_selected_model,
    cost_for,
    normalize_antigravity,
    price_row,
)

EVENTS_CORPUS = ROOT / "corpus" / "events"
EXPECTED_PATH = EVENTS_CORPUS / "expected_events.json"
# Archive-root copies of events fixtures (`.jsonl.zst`), read with --archive-root.
ARCHIVE_CORPUS = ROOT / "corpus" / "events_archive"

# Pinned constants for conformance (mirror the plan's PIN_* names).
PIN_NOW = 1_747_900_000.0
PIN_PERIOD = 86_400
PIN_WIN_START = PIN_NOW - PIN_PERIOD  # == now - period (default win_start)


def iso_z(unix: float) -> str:
    """Format Unix epoch as ISO 8601 UTC string with .000Z suffix."""
    return datetime.fromtimestamp(unix, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )


def turn(
    message_id: str,
    ts: float,
    model: str,
    in_tok: int,
    out_tok: int,
    cache_read: int = 0,
    cache_write: int = 0,
    web_search_requests: int = 0,
) -> dict:
    """Build an assistant-turn dict matching the JSONL schema."""
    usage: dict = {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
    }
    if web_search_requests:
        usage["server_tool_use"] = {"web_search_requests": web_search_requests}
    return {
        "type": "assistant",
        "timestamp": iso_z(ts),
        "message": {
            "id": message_id,
            "role": "assistant",
            "model": model,
            "usage": usage,
        },
    }


def write_fixture(
    name: str, slug: str, session_id: str, lines: "Sequence[dict | str | bytes]"
) -> None:
    """Write a fixture JSONL file at corpus/events/<name>/<slug>/<session_id>.jsonl.

    Dicts are json-dumped, raw strings written verbatim, raw bytes as-is
    (invalid-UTF-8 rungs). Binary mode keeps byte rungs and embedded CR exact."""
    target = EVENTS_CORPUS / name / slug / f"{session_id}.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as f:
        for line in lines:
            if isinstance(line, bytes):
                f.write(line)
            else:
                text = line if isinstance(line, str) else json.dumps(line)
                f.write(text.encode("utf-8"))
            f.write(b"\n")


def expected_record(turn_dict: dict, slug: str, session_id: str) -> dict:
    """Build the events-output record the walker should emit for this turn.

    Field order is fixed per SPEC.md: ts, usd, model, session_id, slug, id.
    The slug is the parent directory name of the .jsonl file, which in our
    fixture layout is the <slug> component passed here (i.e. the directory
    immediately above <session_id>.jsonl).
    """
    msg = turn_dict["message"]
    usage = msg.get("usage") or {}
    ts = datetime.fromisoformat(
        turn_dict["timestamp"].replace("Z", "+00:00")
    ).timestamp()
    usd = cost_for(usage, msg.get("model") or "")
    # Field order fixed: ts, usd, model, session_id, slug, id. A turn with no
    # dedup identity (absent, empty or non-string message.id) emits "".
    turn_id = msg.get("id")
    return {
        "ts": ts,
        "usd": round(usd, 6),
        "model": (msg.get("model") or "").lower(),
        "session_id": session_id,
        "slug": slug,
        "id": turn_id if isinstance(turn_id, str) else "",
    }


# Convenient time anchor: 60 seconds before now, well inside the window.
_IN_WINDOW = PIN_NOW - 60


def fixture_01_empty():
    """Single turn whose timestamp is before the window — expect no output."""
    name = "01-empty"
    slug = "project-alpha"
    session_id = "sess-001"
    ts_prewindow = PIN_NOW - PIN_PERIOD - 100  # 100s before window opens
    lines = [turn("msg-001", ts_prewindow, "claude-sonnet-4-6", 500, 50)]
    write_fixture(name, slug, session_id, lines)
    return name, []  # pre-window → no expected records


def fixture_02_single():
    """One in-window sonnet turn — expect exactly one record."""
    name = "02-single"
    slug = "project-beta"
    session_id = "sess-002"
    t = turn("msg-002", _IN_WINDOW, "claude-sonnet-4-6", 1000, 100)
    write_fixture(name, slug, session_id, [t])
    return name, [expected_record(t, slug, session_id)]


def fixture_03_dedup():
    """Same message.id appears twice in the same session group — only first counts."""
    name = "03-dedup"
    slug = "project-gamma"
    session_id = "sess-003"
    t1 = turn("msg-dup", _IN_WINDOW, "claude-sonnet-4-6", 1000, 100)
    t2 = turn("msg-dup", _IN_WINDOW, "claude-sonnet-4-6", 1000, 100)  # duplicate id
    write_fixture(name, slug, session_id, [t1, t2])
    # Second occurrence is deduplicated — only first record emitted.
    return name, [expected_record(t1, slug, session_id)]


def fixture_04_multi_session():
    """Two sessions under same slug, one opus + one sonnet turn — expect both."""
    name = "04-multi-session"
    slug = "project-delta"
    session_a = "sess-004a"
    session_b = "sess-004b"
    ta = turn("msg-004a", _IN_WINDOW, "claude-opus-4-7", 2000, 300)
    tb = turn("msg-004b", _IN_WINDOW, "claude-sonnet-4-6", 800, 120)
    write_fixture(name, slug, session_a, [ta])
    write_fixture(name, slug, session_b, [tb])
    return name, [
        expected_record(ta, slug, session_a),
        expected_record(tb, slug, session_b),
    ]


def fixture_05_cache_mix():
    """One sonnet turn with cache_read and cache_write tokens."""
    name = "05-cache-mix"
    slug = "project-epsilon"
    session_id = "sess-005"
    t = turn(
        "msg-005",
        _IN_WINDOW,
        "claude-sonnet-4-6",
        in_tok=1000,
        out_tok=200,
        cache_read=10000,
        cache_write=200,
    )
    write_fixture(name, slug, session_id, [t])
    return name, [expected_record(t, slug, session_id)]


def fixture_06_malformed_mixed():
    """Bad JSON line followed by one valid in-window turn — only the good one emits."""
    name = "06-malformed-mixed"
    slug = "project-zeta"
    session_id = "sess-006"
    good = turn("msg-006", _IN_WINDOW, "claude-haiku-4-5", 500, 50)
    lines: list[dict | str] = [
        "this is not JSON",
        good,
    ]
    write_fixture(name, slug, session_id, lines)
    return name, [expected_record(good, slug, session_id)]


def fixture_07_web_search():
    """One in-window opus turn with server-side web searches.

    usd must include $0.01 per request on top of token cost. Exercises the
    events-mode usage parser's descent into the nested server_tool_use object
    (cpp/events.cpp and zig/events.zig parse usage separately from cost mode,
    so this is the only conformance check covering that event-path code).
    """
    name = "07-web-search"
    slug = "project-eta"
    session_id = "sess-007"
    t = turn(
        "msg-007",
        _IN_WINDOW,
        "claude-opus-4-7",
        in_tok=1000,
        out_tok=500,
        web_search_requests=4,
    )
    write_fixture(name, slug, session_id, [t])
    return name, [expected_record(t, slug, session_id)]


def fixture_08_dirty_ladder():
    """A8: dirty-line skip ladder for the events scanner. Same shape as the
    cost-mode dirty ladder — every bad-line variety the line filter must
    reject, sandwiching one valid turn that should be emitted.
    """
    name = "08-dirty-ladder"
    slug = "project-theta"
    session_id = "sess-008"
    good = turn("msg-008-good", _IN_WINDOW, "claude-sonnet-4-6", 1000, 100)
    lines: list[dict | str] = [
        "",
        "   ",
        '{"type":"assistant","timestamp":',
        "this is not JSON at all",
        json.dumps([1, 2, 3]),
        json.dumps(
            {
                "type": "user",
                "timestamp": iso_z(_IN_WINDOW),
                "message": {"role": "user", "content": "hi"},
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "id": "no-ts-events",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 99},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "definitely-not-iso",
                "message": {
                    "role": "assistant",
                    "id": "bad-ts-events",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 99},
                },
            }
        ),
        json.dumps(
            {
                # Space in place of the ISO 'T' separator: rejected everywhere
                # (decided 2026-06-10; rust/cpp previously accepted it).
                "type": "assistant",
                "timestamp": "2026-05-09 11:00:00.000Z",
                "message": {
                    "role": "assistant",
                    "id": "space-sep-ts-events",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 99},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": iso_z(_IN_WINDOW),
                "message": {
                    "role": "user",
                    "id": "role-mismatch-events",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 99},
                },
            }
        ),
        good,
    ]
    write_fixture(name, slug, session_id, lines)
    return name, [expected_record(good, slug, session_id)]


def fixture_09_subagent():
    """A9: assistant turn lives in a subagent transcript
    (`<slug>/<sid>/subagents/agent-*.jsonl`). Events scanner must discover
    and emit it.
    """
    name = "09-subagent"
    slug = "project-iota"
    session_id = "sess-009"
    parent_turn = turn("msg-009-parent", _IN_WINDOW, "claude-opus-4-7", 1000, 200)
    sub_turn = turn("msg-009-sub", _IN_WINDOW, "claude-haiku-4-5", 300, 50)
    # Parent file: <slug>/<session>.jsonl
    write_fixture(name, slug, session_id, [parent_turn])
    # Subagent file: <slug>/<session>/subagents/agent-x.jsonl
    sub_path = EVENTS_CORPUS / name / slug / session_id / "subagents" / "agent-x.jsonl"
    sub_path.parent.mkdir(parents=True, exist_ok=True)
    with open(sub_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(sub_turn))
        f.write("\n")
    return name, [
        expected_record(parent_turn, slug, session_id),
        expected_record(sub_turn, slug, session_id),
    ]


def fixture_10_escape_chars():
    """A13: assistant turn whose model id contains characters that need JSON
    escaping (quotes, backslash, control bytes). Events output must remain
    valid JSON and round-trip exactly.

    Note: the slug also exercises escaping — it comes from a directory
    name, and our fixture loader uses a normal directory name; we exercise
    the model-id and session-id paths here.
    """
    name = "10-escape-chars"
    # Slug is a directory name, so we can't use control bytes here.
    slug = "project-kappa"
    # Session id is a filename stem on disk — keep it Windows-safe (no
    # `\ " : < > | ? *`). The escape-output code path is exercised by the
    # `nasty_model` field below, which sees the same JSON writer.
    session_id = "sess-010-escape-chars"
    nasty_model = 'claude-sonnet-quote"backslash\\newline\ntab\tbs\bff\fcr\rctl\x01'
    t = turn("msg-010", _IN_WINDOW, nasty_model, 1000, 100)
    write_fixture(name, slug, session_id, [t])
    return name, [expected_record(t, slug, session_id)]


def fixture_11_iso_variants():
    """A14: events scanner must accept non-Z ISO offsets and fractional seconds,
    and skip malformed timestamps. Three turns: +05:30 offset, fractional-Z,
    and a malformed timestamp (skipped).
    """
    name = "11-iso-variants"
    slug = "project-lambda"
    session_id = "sess-011"
    from datetime import timedelta

    fresh_utc = datetime.fromtimestamp(_IN_WINDOW, tz=timezone.utc)
    offset = timedelta(hours=5, minutes=30)
    local = fresh_utc + offset
    iso_offset = local.strftime("%Y-%m-%dT%H:%M:%S") + "+05:30"
    iso_frac = fresh_utc.strftime("%Y-%m-%dT%H:%M:%S.123456Z")
    # Build turns by hand to control the timestamp string format exactly.
    t_offset = {
        "type": "assistant",
        "timestamp": iso_offset,
        "message": {
            "id": "msg-011-offset",
            "role": "assistant",
            "model": "claude-opus-4-7",
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 500,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        },
    }
    t_frac = {
        "type": "assistant",
        "timestamp": iso_frac,
        "message": {
            "id": "msg-011-frac",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "usage": {
                "input_tokens": 500,
                "output_tokens": 100,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        },
    }
    t_malformed = {
        "type": "assistant",
        "timestamp": "2026-13-99T99:99:99Z",
        "message": {
            "id": "msg-011-malformed",
            "role": "assistant",
            "model": "claude-opus-4-7",
            "usage": {"input_tokens": 999999},
        },
    }
    write_fixture(name, slug, session_id, [t_offset, t_frac, t_malformed])
    # Expected records: only the two well-formed turns. Compute expected
    # records by reusing expected_record (which parses the timestamp).
    return name, [
        expected_record(t_offset, slug, session_id),
        expected_record(t_frac, slug, session_id),
    ]


def fixture_12_many_sessions():
    """Eight session groups under one slug. Forces the parallel-walk path in
    every impl (worker pools spawn only when the group count exceeds one),
    including the Zig events thread pool that a 1-2 group corpus never hit.
    """
    name = "12-many-sessions"
    slug = "project-mu"
    expected = []
    for n in range(8):
        session_id = f"sess-012-{n}"
        t = turn(f"msg-012-{n}", _IN_WINDOW - n, "claude-sonnet-4-6", 500 + n, 50)
        write_fixture(name, slug, session_id, [t])
        expected.append(expected_record(t, slug, session_id))
    return name, expected


def fixture_13_byte_edges():
    """Byte-level edge shapes for the events scanner: a CRLF-terminated good
    turn, an invalid-UTF-8 line, a lone-surrogate root key, message as a bare
    string, and non-string / >=19-char-malformed timestamps. Only the CRLF
    turn emits a record."""
    name = "13-byte-edges"
    slug = "project-nu"
    session_id = "sess-013"
    good = turn("msg-013-good", _IN_WINDOW, "claude-opus-4-7", 800, 80)
    lines: list[dict | str | bytes] = [
        json.dumps(good) + "\r",
        b"\xff\xfe invalid utf-8 line",
        '{"\\ud800": "lone surrogate key"}',
        json.dumps(
            {
                "type": "assistant",
                "timestamp": iso_z(_IN_WINDOW),
                "message": "bare string",
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": 12345,
                "message": {
                    "role": "assistant",
                    "id": "ev-num-ts",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 5},
                },
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-XX-09TZZ:00:00Z",
                "message": {
                    "role": "assistant",
                    "id": "ev-long-bad-ts",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 5},
                },
            }
        ),
        # Lone-surrogate key inside message, and NO role: strict parsers
        # reject the line, per-key parsers skip the key and then drop the
        # entry for missing role. Either way no record.
        (
            '{"type": "assistant", "timestamp": "%s", "message": '
            '{"\\ud800": 1, "model": "claude-opus-4-7", '
            '"usage": {"input_tokens": 5}}}' % iso_z(_IN_WINDOW)
        ),
    ]
    write_fixture(name, slug, session_id, lines)
    return name, [expected_record(good, slug, session_id)]


def fixture_14_wrong_typed_usage():
    """SPEC "Lenient per-field parsing" (COVERAGE-PLAN item 4): the events
    scanner emits a record for every assistant turn whose wrong-typed fields
    are treated as absent. Mirrors cost fixture 12-wrong-typed-usage; per-turn
    records make the per-field semantics directly assertable. Also includes
    an id-less turn (dedup skipped), unknown usage / server_tool_use keys,
    and the out-of-range numbers that crashed the zig walker pre-fix."""
    name = "14-wrong-typed-usage"
    slug = "project-omicron"
    session_id = "sess-014"

    def rec(ts: float, usd: float, model: str, turn_id: str = "") -> dict:
        return {
            "ts": ts,
            "usd": round(usd, 6),
            "model": model,
            "session_id": session_id,
            "slug": slug,
            "id": turn_id,
        }

    t = _IN_WINDOW
    lines: list[dict | str] = [
        {
            "type": "assistant",
            "timestamp": iso_z(t),
            "message": {
                "role": "assistant",
                "id": "ev-wt-1",
                "model": "claude-sonnet-4-6",
                "usage": "not-an-object",
            },
        },
        {
            "type": "assistant",
            "timestamp": iso_z(t + 1),
            "message": {
                "role": "assistant",
                "id": "ev-wt-2",
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": "abc", "output_tokens": 50},
            },
        },
        {
            "type": "assistant",
            "timestamp": iso_z(t + 2),
            "message": {
                "role": "assistant",
                "id": "ev-wt-3",
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 1.5, "output_tokens": 2e2},
            },
        },
        {
            "type": "assistant",
            "timestamp": iso_z(t + 3),
            "message": {
                "role": "assistant",
                "id": "ev-wt-4",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": -5,
                    "output_tokens": 50,
                    "server_tool_use": "nope",
                },
            },
        },
        {
            "type": "assistant",
            "timestamp": iso_z(t + 4),
            "message": {
                "role": "assistant",
                "id": "ev-wt-5",
                "model": 7,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "server_tool_use": {"web_search_requests": "x", "other": 1},
                },
            },
        },
        {
            "type": "assistant",
            "timestamp": iso_z(t + 5),
            "message": {
                "role": "assistant",
                "id": 42,
                "model": "claude-opus-4-7",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "service_tier": "standard",
                },
            },
        },
        {
            "type": "assistant",
            "timestamp": iso_z(t + 6),
            "message": {
                "role": "assistant",
                "id": "ev-wt-7",
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 1e300, "output_tokens": 5},
            },
        },
        (
            '{"type": "assistant", "timestamp": "%s", "message": '
            '{"role": "assistant", "id": "ev-wt-8", "model": "claude-sonnet-4-6", '
            '"usage": {"input_tokens": 99999999999999999999999, '
            '"output_tokens": 5}}}' % iso_z(t + 7)
        ),
        {
            "type": "assistant",
            "timestamp": iso_z(t + 8),
            "message": {
                "role": "assistant",
                "id": "ev-wt-9",
                "model": "claude-sonnet-4-6",
                "usage": {"server_tool_use": {"web_search_requests": 2.9}},
            },
        },
        {
            "type": "assistant",
            "timestamp": iso_z(t + 9),
            "message": {
                "role": "assistant",
                "model": "claude-haiku-4-5",
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        },
        # Lone-surrogate keys INSIDE usage and server_tool_use, on a line
        # whose role is wrong-typed: every impl emits NO record (strict
        # parsers reject the line, per-key parsers skip the bad keys and
        # then drop the entry for the missing role), while per-key parsers
        # exercise their key-unescape failure arms.
        (
            '{"type": "assistant", "timestamp": "%s", "message": '
            '{"role": 99, "usage": {"\\ud800": 1, "input_tokens": 5, '
            '"server_tool_use": {"\\ud800": 2}}}}' % iso_z(t + 10)
        ),
    ]
    write_fixture(name, slug, session_id, lines)
    son_in, son_out, _ = price_row("claude-sonnet-4-6")
    opus_in, opus_out, _ = price_row("claude-opus-4-7")
    haiku_in, haiku_out, _ = price_row("claude-haiku-4-5")
    return name, [
        rec(t, 0.0, "claude-sonnet-4-6", "ev-wt-1"),
        rec(t + 1, 50 * son_out / 1e6, "claude-sonnet-4-6", "ev-wt-2"),
        rec(t + 2, (1 * son_in + 200 * son_out) / 1e6, "claude-sonnet-4-6", "ev-wt-3"),
        rec(t + 3, 50 * son_out / 1e6, "claude-sonnet-4-6", "ev-wt-4"),
        # Wrong-typed model -> empty string -> sonnet rates.
        rec(t + 4, (100 * son_in + 10 * son_out) / 1e6, "", "ev-wt-5"),
        rec(t + 5, (100 * opus_in + 10 * opus_out) / 1e6, "claude-opus-4-7"),
        rec(t + 6, 5 * son_out / 1e6, "claude-sonnet-4-6", "ev-wt-7"),
        rec(t + 7, 5 * son_out / 1e6, "claude-sonnet-4-6", "ev-wt-8"),
        rec(t + 8, 2 * WEB_SEARCH_COST_USD, "claude-sonnet-4-6", "ev-wt-9"),
        rec(t + 9, (100 * haiku_in + 50 * haiku_out) / 1e6, "claude-haiku-4-5"),
    ]


def fixture_15_price_rows():
    """The same turns as cost fixture 18-price-rows: one per input-or-cache-read
    row of the pricing table, so the events path prices every row too."""
    name = "15-price-rows"
    slug = "project-pi"
    session_id = "sess-015"
    turns = []
    for index, (model, usage) in enumerate(price_row_cases(), start=1):
        turns.append(
            {
                "type": "assistant",
                "timestamp": iso_z(_IN_WINDOW + index),
                "message": {
                    "id": f"msg-015-{index:02d}",
                    "role": "assistant",
                    "model": model,
                    "usage": usage,
                },
            }
        )
    write_fixture(name, slug, session_id, turns)
    return name, [expected_record(t, slug, session_id) for t in turns]


def fixture_16_antigravity():
    """An Antigravity brain directory under the root: each PLANNER_RESPONSE
    is one event with slug "antigravity", the brain directory name as the
    session id and the lowercased model. A line with no model prices at the
    default row and reports an empty model (events has no carry-forward);
    the repeated step index is a duplicate."""
    name = "16-antigravity"
    brain = "brain-events"

    def planner(step_index: "int | float", offset: float, model: str | None, **tokens):
        line = {
            "type": "PLANNER_RESPONSE",
            "step_index": step_index,
            "created_at": iso_z(_IN_WINDOW + offset),
            **tokens,
        }
        if model is not None:
            line["model"] = model
        return line

    lines = [
        {"type": "USER_INPUT", "step_index": 0, "created_at": iso_z(_IN_WINDOW)},
        planner(1, 1, "Gemini-3-Pro", input_tokens=1000, output_tokens=200),
        planner(2, 2, "Carbon", input_tokens=3000, cache_read_tokens=4000),
        planner(2, 3, "Carbon", input_tokens=9000, output_tokens=9000),
        planner(3, 4, None, input_tokens=500, cache_creation_tokens=700),
        # A float step index gives no id: both lines are emitted with "".
        planner(4.5, 5, "Carbon", input_tokens=100),
        planner(4.5, 6, "Carbon", input_tokens=100),
    ]
    target = EVENTS_CORPUS / name / brain / ".system_generated" / "logs"
    target.mkdir(parents=True, exist_ok=True)
    with open(target / "transcript.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for line in lines:
            f.write(json.dumps(line) + "\n")
    records = []
    for line in (lines[1], lines[2], lines[4], lines[5], lines[6]):
        turn_dict = normalize_antigravity(line)
        turn_dict["message"]["model"] = turn_dict["message"]["model"] or ""
        records.append(expected_record(turn_dict, "antigravity", brain))
    return name, records


def fixture_18_antigravity_settings_model():
    """A planner line that names no model reports and prices the model the
    latest settings-change line selected; settings lines are not events and a
    Claude line never takes the selection."""
    name = "18-antigravity-settings-model"
    brain = "brain-selected"

    def planner(step_index: int, model: str | None = None) -> dict:
        line = {
            "type": "PLANNER_RESPONSE",
            "step_index": step_index,
            "created_at": iso_z(_IN_WINDOW + step_index),
            "input_tokens": 1_000_000,
        }
        if model is not None:
            line["model"] = model
        return line

    claude = turn("msg-018", _IN_WINDOW + 8, "claude-sonnet-4-6", 1000, 100)
    del claude["message"]["model"]
    lines = [
        planner(1),
        settings_change(_IN_WINDOW, "None", "Gemini 4 Neon (High)"),
        planner(2),
        planner(3, "Carbon"),
        planner(4, ""),
        settings_change(_IN_WINDOW, "Gemini 4 Neon (High)", "Orchestrator (Carbon)"),
        planner(5),
        claude,
    ]
    target = EVENTS_CORPUS / name / brain / ".system_generated" / "logs"
    target.mkdir(parents=True, exist_ok=True)
    with open(target / "transcript.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for line in lines:
            f.write(json.dumps(line) + "\n")

    selections = ("", "gemini-4-neon-high", "", "gemini-4-neon-high")
    selections += ("orchestrator-carbon",)
    planners = (lines[0], lines[2], lines[3], lines[4], lines[6])
    records = []
    for line, selected_model in zip(planners, selections):
        turn_dict = apply_selected_model(normalize_antigravity(line), selected_model)
        turn_dict["message"]["model"] = turn_dict["message"]["model"] or ""
        records.append(expected_record(turn_dict, "antigravity", brain))
    claude["message"]["model"] = ""
    records.append(expected_record(claude, "antigravity", brain))
    return name, records


def _turn_ids_lines() -> "tuple[dict, dict, dict, dict]":
    """Shared turns for the live and archive turn-id fixtures: two distinct
    turns of one session that share ts and model, a copy of the first turn
    (the dedup case) and a turn with no message id."""
    first = turn("msg-017-first", _IN_WINDOW, "claude-sonnet-4-6", 1000, 100)
    second = turn("msg-017-second", _IN_WINDOW, "claude-sonnet-4-6", 2000, 300)
    copy = turn("msg-017-first", _IN_WINDOW, "claude-sonnet-4-6", 1000, 100)
    no_id = turn("", _IN_WINDOW, "claude-sonnet-4-6", 500, 50)
    del no_id["message"]["id"]
    return first, second, copy, no_id


def fixture_17_turn_ids():
    """The id field: distinct turns that share session, model and timestamp
    get different ids; the same turn in the parent transcript and a subagent
    transcript emits once; a turn with no message id emits an empty id."""
    name = "17-turn-ids"
    slug = "project-xi"
    session_id = "sess-017"
    first, second, copy, no_id = _turn_ids_lines()
    write_fixture(name, slug, session_id, [first, second, no_id])
    sub_path = EVENTS_CORPUS / name / slug / session_id / "subagents" / "agent-x.jsonl"
    sub_path.parent.mkdir(parents=True, exist_ok=True)
    with open(sub_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(copy) + "\n")
    return name, [
        expected_record(first, slug, session_id),
        expected_record(second, slug, session_id),
        expected_record(no_id, slug, session_id),
    ]


def write_archive_turn_ids() -> None:
    """The same transcripts as fixture 17, zstd-compressed under an archive
    root, so `events --archive-root` must report the same ids as the live read."""
    first, second, copy, no_id = _turn_ids_lines()
    host = ARCHIVE_CORPUS / "17-turn-ids" / "host1" / "project-xi"
    write_jsonl_zst(host / "sess-017.jsonl.zst", [first, second, no_id])
    write_jsonl_zst(host / "sess-017" / "subagents" / "agent-x.jsonl.zst", [copy])


FIXTURES = [
    fixture_01_empty,
    fixture_02_single,
    fixture_03_dedup,
    fixture_04_multi_session,
    fixture_05_cache_mix,
    fixture_06_malformed_mixed,
    fixture_07_web_search,
    fixture_08_dirty_ladder,
    fixture_09_subagent,
    fixture_10_escape_chars,
    fixture_11_iso_variants,
    fixture_12_many_sessions,
    fixture_13_byte_edges,
    fixture_14_wrong_typed_usage,
    fixture_15_price_rows,
    fixture_16_antigravity,
    fixture_17_turn_ids,
    fixture_18_antigravity_settings_model,
]


def _require_zstandard() -> None:
    """Fail before mutating checked-in fixtures when `zstandard` is missing."""
    try:
        importlib.import_module("zstandard")
    except ModuleNotFoundError:
        print(
            "error: shared/generate_events_corpus.py requires the Python "
            "'zstandard' package to write .jsonl.zst archive fixtures "
            "(install with: pip install zstandard).",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


def main() -> None:
    _require_zstandard()
    # Wipe and regenerate the events corpus so deletions take effect.
    if EVENTS_CORPUS.exists():
        for path in sorted(EVENTS_CORPUS.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        EVENTS_CORPUS.rmdir()
    EVENTS_CORPUS.mkdir(parents=True, exist_ok=True)

    fixtures_map: dict[str, list[dict]] = {}
    total_records = 0

    for build in FIXTURES:
        name, records = build()
        fixtures_map[name] = records
        total_records += len(records)

    if ARCHIVE_CORPUS.exists():
        for path in sorted(ARCHIVE_CORPUS.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        ARCHIVE_CORPUS.rmdir()
    write_archive_turn_ids()

    expected = {
        "pin_now": PIN_NOW,
        "pin_period": PIN_PERIOD,
        "pin_win_start": PIN_WIN_START,
        "fixtures": fixtures_map,
    }

    with open(EXPECTED_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(expected, f, indent=2)
        f.write("\n")

    print(
        f"Wrote {total_records} expected records across {len(FIXTURES)} fixtures "
        f"to {EXPECTED_PATH}"
    )


if __name__ == "__main__":
    main()
