"""Synthesize the conformance corpus and compute expected outputs in one pass.

Run from anywhere; writes to `shared/corpus/` and `shared/expected.json`
relative to this file. Re-run any time the fixtures or pricing change.

Each fixture is a small JSONL file (or directory of files) under
`shared/corpus/`. The expected output for each fixture is computed by the
SAME logic the spec mandates, then locked into `shared/expected.json`.
Languages must reproduce these values to within $0.01.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from pricing_model import (
    antigravity_selected_model,
    apply_selected_model,
    cost_for,
    normalize_antigravity,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# The price table lives with the model's unit tests (ci/test_pricing_model.py);
# the price fixtures reuse its rows so the table has one home.
from ci.test_pricing_model import COST_CASES  # noqa: E402

ROOT = Path(__file__).resolve().parent
CORPUS = ROOT / "corpus"
EXPECTED_PATH = ROOT / "expected.json"

# Pinned "now" for conformance: 2026-05-09 12:00:00 UTC.
NOW_UNIX = 1778414400.0
PERIOD_SECONDS = 86400  # 1 day -> period_cutoff = NOW - 1 day
WIN_START_UNIX = NOW_UNIX - 6 * 3600  # 6 hours ago


def iso(unix: float) -> str:
    return datetime.fromtimestamp(unix, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )


def turn(
    model: str,
    ts_unix: float,
    *,
    msg_id: str | None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    web_search_requests: int = 0,
) -> dict:
    usage: dict = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
    }
    # Only emit the nested server_tool_use object when there are searches,
    # so fixtures also exercise the absent-object path (web count -> 0).
    if web_search_requests:
        usage["server_tool_use"] = {"web_search_requests": web_search_requests}
    return {
        "type": "assistant",
        "timestamp": iso(ts_unix),
        "message": {
            "role": "assistant",
            "id": msg_id,
            "model": model,
            "usage": usage,
        },
    }


class Unterminated(str):
    """A raw final line written without its trailing newline (a transcript
    cut off mid-write). Only valid as the last entry of a file."""


def write_jsonl(path: Path, entries: list[dict | str | bytes]) -> None:
    """Write one entry per line. Dicts are json-dumped; raw strings are
    written verbatim (malformed-line rungs); raw bytes are written as-is
    (invalid-UTF-8 rungs); an Unterminated string gets no newline. Binary
    mode keeps byte rungs and embedded CR exact on every platform."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        for entry in entries:
            if isinstance(entry, bytes):
                f.write(entry)
            else:
                text = entry if isinstance(entry, str) else json.dumps(entry)
                f.write(text.encode("utf-8"))
            if not isinstance(entry, Unterminated):
                f.write(b"\n")


# Replica compresses transcripts at zstd level 10 (packages/replica/replica/
# compress.py::ZSTD_LEVEL). Fixtures use the same level so a committed
# .jsonl.zst is representative of a real archive file. The generator is
# deterministic: the same entries at the same level produce the same bytes
# from a given zstandard build, and a different build still decodes to the
# same plaintext, which is all conformance compares.
ZSTD_LEVEL = 10


def write_jsonl_zst(path: Path, entries: list) -> None:
    """Encode `entries` exactly as write_jsonl does, then zstd-compress the
    whole buffer into `path`. `path` must already end in `.jsonl.zst`."""
    import zstandard

    buffer = bytearray()
    for entry in entries:
        if isinstance(entry, bytes):
            buffer += entry
        else:
            text = entry if isinstance(entry, str) else json.dumps(entry)
            buffer += text.encode("utf-8")
        buffer += b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    compressor = zstandard.ZstdCompressor(level=ZSTD_LEVEL)
    path.write_bytes(compressor.compress(bytes(buffer)))


# Build fixtures and walk them inline to compute expected outputs.
# Each fixture entry: (group_key, files_dict). files_dict maps relative path
# (under CORPUS) to its list of JSONL entries (dicts or raw strings for
# malformed-line cases).

period_cutoff = NOW_UNIX - PERIOD_SECONDS

# Convenient time anchors for fixtures
FRESH = NOW_UNIX - 1800  # 30 min ago: in trailing AND in window
RECENT = NOW_UNIX - 5 * 3600  # 5h ago: in trailing AND in window
PRE_WIN = NOW_UNIX - 12 * 3600  # 12h ago: in trailing, NOT in window
OLD = NOW_UNIX - 2 * 86400  # 2 days ago: out of trailing AND window
# Future anchor after NOW so it lands in BOTH buckets (no upper bound on ts).
FUTURE_TS = datetime(2026, 9, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp()


def fixture_01_single_parent():
    """One parent with mixed-model turns; all in BOTH buckets."""
    slug = "01-single-parent"
    sid = "alpha"
    turns = [
        turn(
            "claude-opus-4-7",
            FRESH,
            msg_id="m01",
            input_tokens=1000,
            output_tokens=500,
            cache_read=10000,
            cache_write=2000,
        ),
        turn(
            "claude-sonnet-4-6",
            RECENT,
            msg_id="m02",
            input_tokens=500,
            output_tokens=200,
            cache_read=5000,
            cache_write=0,
        ),
        turn(
            "claude-haiku-4-5", FRESH, msg_id="m03", input_tokens=100, output_tokens=50
        ),
    ]
    return slug, {f"{sid}.jsonl": turns}


def fixture_02_parent_acompact():
    """Parent + acompact-subagent share msg ids -> dedup must apply."""
    slug = "02-parent-acompact"
    sid = "beta"
    parent_turns = [
        turn(
            "claude-opus-4-7",
            FRESH,
            msg_id="shared-1",
            input_tokens=2000,
            output_tokens=1000,
        ),
        turn(
            "claude-opus-4-7",
            RECENT,
            msg_id="shared-2",
            input_tokens=2000,
            output_tokens=1000,
        ),
        turn(
            "claude-sonnet-4-6",
            FRESH,
            msg_id="parent-only",
            input_tokens=500,
            output_tokens=200,
        ),
    ]
    subagent_turns = [
        turn(
            "claude-opus-4-7",
            FRESH,
            msg_id="shared-1",
            input_tokens=2000,
            output_tokens=1000,
        ),  # dup -> skip
        turn(
            "claude-opus-4-7",
            RECENT,
            msg_id="shared-2",
            input_tokens=2000,
            output_tokens=1000,
        ),  # dup -> skip
        turn(
            "claude-haiku-4-5",
            FRESH,
            msg_id="sub-only",
            input_tokens=300,
            output_tokens=100,
        ),
    ]
    return slug, {
        f"{sid}.jsonl": parent_turns,
        f"{sid}/subagents/agent-acompact-x.jsonl": subagent_turns,
    }


def fixture_03_malformed_lines():
    """Malformed JSON, missing fields, non-assistant role -- all skipped."""
    slug = "03-malformed-lines"
    sid = "gamma"
    entries = [
        "this is not JSON",
        '{"unclosed":',
        json.dumps({"type": "user", "message": {"role": "user"}}),
        json.dumps({"type": "assistant", "message": {"role": "user"}}),  # wrong role
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "id": "no-ts",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 100},
                },
            }
        ),
        # missing timestamp -> skipped
        turn(
            "claude-opus-4-7", FRESH, msg_id="ok", input_tokens=1000, output_tokens=500
        ),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "claude-opus-4-7",
                    "usage": {},
                    "id": "bad-ts",
                },
                "timestamp": "not-a-timestamp",
            }
        ),
        # bad timestamp -> skipped
    ]
    return slug, {f"{sid}.jsonl": entries}


def fixture_04_empty():
    """Zero-byte file."""
    slug = "04-empty"
    return slug, {"empty.jsonl": []}


def fixture_05_out_of_range():
    """All turns predate period_cutoff -> contribute zero."""
    slug = "05-out-of-range"
    sid = "delta"
    turns = [
        turn(
            "claude-opus-4-7",
            OLD,
            msg_id="old1",
            input_tokens=999999,
            output_tokens=999999,
        ),
        turn(
            "claude-opus-4-7",
            OLD,
            msg_id="old2",
            input_tokens=999999,
            output_tokens=999999,
        ),
    ]
    return slug, {f"{sid}.jsonl": turns}


def fixture_06_period_only():
    """Turn is in the period (trailing) but predates win_start."""
    slug = "06-period-only"
    sid = "epsilon"
    turns = [
        turn(
            "claude-opus-4-7",
            PRE_WIN,
            msg_id="p1",
            input_tokens=1000,
            output_tokens=500,
        ),
        # Above is between period_cutoff and win_start: in trailing only.
        turn(
            "claude-opus-4-7", FRESH, msg_id="p2", input_tokens=1000, output_tokens=500
        ),
        # Above is in BOTH buckets.
    ]
    return slug, {f"{sid}.jsonl": turns}


def fixture_07_unknown_model():
    """Unknown model family -> falls back to sonnet rates."""
    slug = "07-unknown-model"
    sid = "zeta"
    turns = [
        turn(
            "claude-mystery-x", FRESH, msg_id="u1", input_tokens=1000, output_tokens=500
        ),  # priced as sonnet
    ]
    return slug, {f"{sid}.jsonl": turns}


def fixture_08_web_search():
    """Server-side web search: $0.01 per request on top of token cost.

    Both turns fall in trailing AND window. 5 + 3 = 8 searches -> $0.08
    added beyond tokens, far above the $0.01 tolerance, so an impl that
    ignores web search (or mis-parses the nested server_tool_use object)
    fails. The other fixtures omit server_tool_use, covering the absent case.
    """
    slug = "08-web-search"
    sid = "eta"
    turns = [
        turn(
            "claude-opus-4-7",
            FRESH,
            msg_id="ws1",
            input_tokens=1000,
            output_tokens=500,
            web_search_requests=5,
        ),
        turn(
            "claude-sonnet-4-6",
            RECENT,
            msg_id="ws2",
            input_tokens=200,
            output_tokens=100,
            web_search_requests=3,
        ),
    ]
    return slug, {f"{sid}.jsonl": turns}


def dirty_ladder_entries(good_msg_id: str = "dirty-good") -> list[dict | str]:
    """A reusable "skip-ladder" sequence of bad/dirty lines + one good turn.

    Exercises (A8 in COVERAGE-GAPS.md) the shared line filter used by cost,
    events, beacons, and search scanners. Each implementation must SKIP
    every bad line without crashing and ONLY count the single good turn at
    the end. The good turn is anchored at FRESH so its cost lands in both
    trailing and window buckets.

    Bad-line ladder (each kind appears at least once):
      1. blank line
      2. line of only whitespace
      3. malformed JSON (unclosed object)
      4. malformed JSON (bareword garbage)
      5. non-object root (a JSON array)
      6. non-assistant role ({"type":"user", role:"user"})
      7. assistant with empty content array
      8. assistant missing `timestamp` field
      9. assistant with unparseable timestamp
     10. assistant with role mismatch (type=assistant but role=user)
    Then one valid assistant turn that should be counted.
    """
    entries: list[dict | str] = [
        "",  # 1: blank
        "   ",  # 2: whitespace only
        '{"type":"assistant","timestamp":',  # 3: unclosed JSON
        "this is not JSON at all",  # 4: bareword garbage
        json.dumps([1, 2, 3]),  # 5: non-object root
        json.dumps(
            {  # 6: user role -- not assistant
                "type": "user",
                "timestamp": iso(FRESH),
                "message": {"role": "user", "content": "hi"},
            }
        ),
        json.dumps(
            {  # 7: missing timestamp
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "id": "no-ts",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 99},
                },
            }
        ),
        json.dumps(
            {  # 8: unparseable timestamp
                "type": "assistant",
                "timestamp": "definitely-not-iso",
                "message": {
                    "role": "assistant",
                    "id": "bad-ts",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 99},
                },
            }
        ),
        json.dumps(
            {  # 8b: space in place of the
                # ISO 'T' separator -- digit-positional parsers must reject it
                # (decided 2026-06-10; rust/cpp previously accepted it).
                "type": "assistant",
                "timestamp": "2026-05-09 11:00:00.000Z",
                "message": {
                    "role": "assistant",
                    "id": "space-sep-ts",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 99},
                },
            }
        ),
        json.dumps(
            {  # 9: type=assistant, role=user
                "type": "assistant",
                "timestamp": iso(FRESH),
                "message": {
                    "role": "user",
                    "id": "role-mismatch",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 99},
                },
            }
        ),
        turn(
            "claude-sonnet-4-6",
            FRESH,
            msg_id=good_msg_id,
            input_tokens=1000,
            output_tokens=500,
        ),  # the one good turn
    ]
    return entries


def fixture_09_dirty_ladder():
    """Reusable dirty/skip-ladder fixture (A8). Every line except the last
    is malformed or rejected by the line filter; only the last turn counts.
    """
    slug = "09-dirty-ladder"
    sid = "theta"
    return slug, {f"{sid}.jsonl": dirty_ladder_entries()}


def fixture_10_iso_variants():
    """ISO 8601 timestamp variants (A14): non-Z offset, fractional seconds,
    and a malformed timestamp side-by-side. Only the well-formed entries
    contribute to the totals; the malformed one is skipped per the line
    filter without crashing.
    """
    slug = "10-iso-variants"
    sid = "iota"
    # Build ISO strings with non-Z offset and fractional seconds, both
    # equivalent to FRESH (so an impl that accepts them produces the
    # expected cost). Using FRESH directly so both land in trailing+window.
    fresh_utc = datetime.fromtimestamp(FRESH, tz=timezone.utc)
    # 1) Non-Z numeric offset (+05:30) — local clock = UTC + 5h30m.
    from datetime import timedelta

    offset = timedelta(hours=5, minutes=30)
    local = fresh_utc + offset
    iso_offset = local.strftime("%Y-%m-%dT%H:%M:%S") + "+05:30"
    # 2) Fractional seconds with Z (e.g., .123456Z) — same FRESH.
    iso_frac = fresh_utc.strftime("%Y-%m-%dT%H:%M:%S.123456Z")
    entries: list[dict | str] = [
        # Non-Z numeric offset → equivalent FRESH timestamp.
        json.dumps(
            {
                "type": "assistant",
                "timestamp": iso_offset,
                "message": {
                    "role": "assistant",
                    "id": "iso-offset",
                    "model": "claude-opus-4-7",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 500,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    },
                },
            }
        ),
        # Fractional seconds → also FRESH.
        json.dumps(
            {
                "type": "assistant",
                "timestamp": iso_frac,
                "message": {
                    "role": "assistant",
                    "id": "iso-frac",
                    "model": "claude-sonnet-4-6",
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": 100,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    },
                },
            }
        ),
        # Malformed timestamp → skipped.
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-13-99T99:99:99Z",
                "message": {
                    "role": "assistant",
                    "id": "iso-malformed",
                    "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 999999},
                },
            }
        ),
    ]
    return slug, {f"{sid}.jsonl": entries}


def fixture_11_byte_edges():
    """Byte-level and per-field edge shapes the line filter must survive:
    CRLF line endings, an invalid-UTF-8 line, duplicate message ids inside
    one file, wrong-typed usage fields (parse to zero everywhere), message
    as a bare string / null, a lone-surrogate root key, non-string and
    >=19-char-malformed timestamps, and a pre-1970 timestamp (skipped as
    out-of-range, but the date math must not blow up)."""
    slug = "11-byte-edges"
    sid = "kappa"
    good = turn(
        "claude-opus-4-7", FRESH, msg_id="be-good", input_tokens=1000, output_tokens=500
    )
    dup = turn(
        "claude-sonnet-4-6", FRESH, msg_id="be-dup", input_tokens=400, output_tokens=200
    )
    pre_epoch = dict(
        turn(
            "claude-opus-4-7",
            FRESH,
            msg_id="be-1965",
            input_tokens=777777,
            output_tokens=777777,
        )
    )
    pre_epoch["timestamp"] = "1965-03-01T00:00:00Z"
    entries: list[dict | str | bytes] = [
        # CRLF-terminated good turn (the \r must be stripped, then counted).
        json.dumps(good) + "\r",
        b"\xff\xfe invalid utf-8 line",
        '{"\\ud800": "lone surrogate key"}',
        dup,
        dup,  # same message id -> second occurrence deduped
        {"type": "assistant", "timestamp": iso(FRESH), "message": "bare"},
        {"type": "assistant", "timestamp": iso(FRESH), "message": None},
        {
            "type": "assistant",
            "timestamp": 12345,
            "message": {
                "role": "assistant",
                "id": "be-num-ts",
                "model": "claude-opus-4-7",
                "usage": {"input_tokens": 5},
            },
        },
        {
            "type": "assistant",
            "timestamp": "2026-XX-09TZZ:00:00Z",
            "message": {
                "role": "assistant",
                "id": "be-long-bad-ts",
                "model": "claude-opus-4-7",
                "usage": {"input_tokens": 5},
            },
        },
        # Wrong-typed usage values: every impl prices them as zero (whether
        # it rejects the line or zeroes the fields), so totals agree.
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "be-bad-usage",
                "model": "claude-opus-4-7",
                "usage": {
                    "input_tokens": "many",
                    "output_tokens": None,
                    "cache_read_input_tokens": [],
                    "cache_creation_input_tokens": {},
                },
            },
        },
        # Lone-surrogate keys at message / usage / server_tool_use depth:
        # strict parsers reject the line, per-key parsers skip the key; all
        # carried costs are zero, so totals agree either way.
        (
            '{"type": "assistant", "timestamp": "%s", "message": '
            '{"\\ud800": 1, "role": "assistant", "id": "be-msg-badkey", '
            '"model": "claude-opus-4-7", "usage": {}}}' % iso(FRESH)
        ),
        (
            '{"type": "assistant", "timestamp": "%s", "message": '
            '{"role": "assistant", "id": "be-usage-badkey", '
            '"model": "claude-opus-4-7", "usage": {"\\ud800": 1}}}' % iso(FRESH)
        ),
        (
            '{"type": "assistant", "timestamp": "%s", "message": '
            '{"role": "assistant", "id": "be-stu-badkey", '
            '"model": "claude-opus-4-7", '
            '"usage": {"server_tool_use": {"\\ud800": 1}}}}' % iso(FRESH)
        ),
        # Wrong-shaped usage / server_tool_use containers and a wrong-typed
        # web_search_requests: all price to zero in every impl.
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "be-usage-str",
                "model": "claude-opus-4-7",
                "usage": "notanobject",
            },
        },
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "be-stu-scalar",
                "model": "claude-opus-4-7",
                "usage": {"server_tool_use": 5},
            },
        },
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "be-stu-wrong-typed",
                "model": "claude-opus-4-7",
                "usage": {"server_tool_use": {"web_search_requests": "five"}},
            },
        },
        pre_epoch,
    ]
    return slug, {f"{sid}.jsonl": entries}


def fixture_12_wrong_typed_usage():
    """SPEC "Lenient per-field parsing" (COVERAGE-PLAN item 4): wrong-typed
    usage fields never poison the line. Numeric tokens truncate toward zero
    (1.5 -> 1, 2e2 -> 200), out-of-range numbers (negative, 1e300, 24-digit
    integers) price as absent without panicking, non-number tokens price as
    absent, wrong-typed model/id behave as missing, unknown usage /
    server_tool_use keys are skipped, and an id-less assistant turn still
    counts (no dedup participation)."""
    slug = "12-wrong-typed-usage"
    sid = "wrongu"
    entries: list[dict | str] = [
        # usage is not an object -> zero-usd turn, still counted.
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "wt-1",
                "model": "claude-sonnet-4-6",
                "usage": "not-an-object",
            },
        },
        # One wrong-typed field among good ones -> only that field absent.
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "wt-2",
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": "abc", "output_tokens": 50},
            },
        },
        # Fractional + exponent numbers truncate toward zero (1.5 -> 1,
        # 2e2 -> 200).
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "wt-3",
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 1.5, "output_tokens": 2e2},
            },
        },
        # Negative count absent; non-object server_tool_use absent.
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "wt-4",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": -5,
                    "output_tokens": 50,
                    "server_tool_use": "nope",
                },
            },
        },
        # Wrong-typed model -> empty model -> sonnet rates; wrong-typed
        # web_search_requests absent; unknown server_tool_use key skipped.
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "wt-5",
                "model": 7,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "server_tool_use": {"web_search_requests": "x", "other": 1},
                },
            },
        },
        # Wrong-typed id -> no dedup participation; unknown usage key skipped.
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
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
        # Out-of-u64-range numbers price as absent and MUST NOT panic
        # (1e300 aborted the zig walker before the 2026-06-10 fix).
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "wt-7",
                "model": "claude-sonnet-4-6",
                "usage": {"input_tokens": 1e300, "output_tokens": 5},
            },
        },
        (
            '{"type": "assistant", "timestamp": "%s", "message": '
            '{"role": "assistant", "id": "wt-8", "model": "claude-sonnet-4-6", '
            '"usage": {"input_tokens": 99999999999999999999999, '
            '"output_tokens": 5}}}' % iso(FRESH)
        ),
        # Fractional web_search_requests truncates (2.9 -> 2 -> $0.02).
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "id": "wt-9",
                "model": "claude-sonnet-4-6",
                "usage": {"server_tool_use": {"web_search_requests": 2.9}},
            },
        },
        # No id field at all -> counted, dedup is skipped for this turn.
        {
            "type": "assistant",
            "timestamp": iso(FRESH),
            "message": {
                "role": "assistant",
                "model": "claude-haiku-4-5",
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        },
    ]
    return slug, {f"{sid}.jsonl": entries}


def fixture_13_fable():
    """Fable family (claude-fable-5) prices at $10/$50, not the $3/$15
    unknown-family fallback. Anchored at FRESH -> both buckets."""
    slug = "13-fable"
    sid = "fable"
    turns = [
        turn(
            "claude-fable-5",
            FRESH,
            msg_id="fa1",
            input_tokens=1000,
            output_tokens=500,
            cache_read=10000,
            cache_write=2000,
        ),
    ]
    return slug, {f"{sid}.jsonl": turns}


def fixture_14_mythos():
    """Mythos ids also map to the Fable family ($10/$50). Exercises the
    second alternative of the fable/mythos matcher."""
    slug = "14-mythos"
    sid = "mythos"
    turns = [
        turn(
            "claude-mythos-preview",
            FRESH,
            msg_id="my1",
            input_tokens=1000,
            output_tokens=500,
            cache_read=10000,
            cache_write=2000,
        ),
    ]
    return slug, {f"{sid}.jsonl": turns}


def fixture_15_sonnet5():
    """Sonnet 5 and 5.5 keep their version rates on both sides of September."""
    slug = "15-sonnet5"
    sid = "sonnet5"
    turns = []
    for model, prefix in (("claude-sonnet-5", "s5"), ("claude-sonnet-5-5", "s55")):
        for timestamp, suffix in ((FRESH, "pre"), (FUTURE_TS, "post")):
            turns.append(
                turn(
                    model,
                    timestamp,
                    msg_id=f"{prefix}{suffix}",
                    input_tokens=100_000,
                    output_tokens=500,
                    cache_read=10000,
                    cache_write=2000,
                )
            )
    return slug, {f"{sid}.jsonl": turns}


def fixture_17_sonnet45_noncollision():
    """Regression guard: claude-sonnet-4-5 must NOT match the "sonnet-5"
    branch (no such substring) and prices at the generic sonnet $3/$15.
    claude-sonnet-50 guards the near miss: it contains the "sonnet-5" stem
    but its tail ("0") is neither "-", "[" nor end of id (and is not
    "[-.]5"), so the scan rejects the tail and also prices at the generic
    sonnet $3/$15. One turn is dated after NOW (FUTURE_TS), so it lands in both buckets
    like the FRESH turn: no row consults the timestamp."""
    slug = "17-sonnet45-noncollision"
    sid = "sonnet45"
    turns = [
        turn(
            "claude-sonnet-4-5",
            FUTURE_TS,
            msg_id="s45a",
            input_tokens=1000,
            output_tokens=500,
            cache_read=10000,
            cache_write=2000,
        ),
        turn(
            "claude-sonnet-4-5",
            FRESH,
            msg_id="s45b",
            input_tokens=1000,
            output_tokens=500,
            cache_read=10000,
            cache_write=2000,
        ),
        turn(
            "claude-sonnet-50",
            FRESH,
            msg_id="s50a",
            input_tokens=1000,
            output_tokens=500,
            cache_read=10000,
            cache_write=2000,
        ),
    ]
    return slug, {f"{sid}.jsonl": turns}


def raw_turn(model: str, ts_unix: float, msg_id: str, usage: dict) -> dict:
    """An assistant turn carrying `usage` verbatim (nested cache_creation etc.)."""
    return {
        "type": "assistant",
        "timestamp": iso(ts_unix),
        "message": {"role": "assistant", "id": msg_id, "model": model, "usage": usage},
    }


def _checked_cases(selector) -> list[tuple[str, dict]]:
    """Rows of the pricing table picked by `selector`, each cross-checked
    against the table's expected dollars so a drifting model fails loudly."""
    rows = []
    for model, usage, expected in COST_CASES:
        if selector(model, usage):
            assert abs(cost_for(usage, model) - expected) < 1e-9, (model, usage)
            rows.append((model, usage))
    return rows


def is_input_or_read_only(usage: dict) -> bool:
    return set(usage) <= {"input_tokens", "cache_read_input_tokens"}


def price_row_cases() -> list[tuple[str, dict]]:
    """Every table row priced by input and/or cache-read tokens alone."""
    return _checked_cases(lambda _model, usage: is_input_or_read_only(usage))


def price_row_turns(id_prefix: str) -> list[dict]:
    return [
        raw_turn(model, FRESH, f"{id_prefix}{index:02d}", usage)
        for index, (model, usage) in enumerate(price_row_cases(), start=1)
    ]


def fixture_18_price_rows():
    """One turn per input-or-cache-read-only row of the pricing table."""
    return "18-price-rows", {"price-rows.jsonl": price_row_turns("pr")}


def fixture_19_cache_write_ttl():
    """The cache-write rows: 1h, 5m, flat, and flat plus a 1h split."""
    cases = _checked_cases(
        lambda _model, usage: (
            "cache_creation" in usage or "cache_creation_input_tokens" in usage
        )
    )
    turns = [
        raw_turn(model, FRESH, f"cw{index:02d}", usage)
        for index, (model, usage) in enumerate(cases, start=1)
    ]
    return "19-cache-write-ttl", {"cache-write.jsonl": turns}


def fixture_20_haiku55_tiers():
    """The three Haiku 5.5 rows: at, over and cache-read-over the 100k tier."""
    cases = _checked_cases(lambda model, _usage: "haiku-5-5" in model)
    turns = [
        raw_turn(model, FRESH, f"hk{index:02d}", usage)
        for index, (model, usage) in enumerate(cases, start=1)
    ]
    return "20-haiku55-tiers", {"haiku55.jsonl": turns}


def fixture_31_opus_sonnet_56():
    """Opus 5.6 and Sonnet 5.6 rates with all four token kinds on one turn."""
    turns = [
        turn(
            model,
            FRESH,
            msg_id=msg_id,
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read=10_000_000,
            cache_write=1_000_000,
        )
        for model, msg_id in (("claude-opus-5-6", "o56"), ("claude-sonnet-5-6", "s56"))
    ]
    return "31-opus-sonnet-56", {"opus-sonnet-56.jsonl": turns}


def planner_response(step_index: int, ts_unix: float, **tokens: int) -> dict:
    return {
        "type": "PLANNER_RESPONSE",
        "step_index": step_index,
        "created_at": iso(ts_unix),
        "model": "carbon",
        **tokens,
    }


def fixture_21_antigravity():
    """A root holding a normal session and an Antigravity brain transcript.
    Step 2 repeats with different tokens, so dedup must keep the first."""
    transcript = [
        {"type": "USER_INPUT", "step_index": 0, "created_at": iso(FRESH)},
        planner_response(
            1,
            FRESH,
            input_tokens=1000,
            cache_read_tokens=2000,
            cache_creation_tokens=500,
            output_tokens=100,
        ),
        planner_response(
            2,
            RECENT,
            input_tokens=3000,
            cache_read_tokens=4000,
            cache_creation_tokens=0,
            output_tokens=200,
        ),
        planner_response(
            2,
            RECENT,
            input_tokens=9000,
            cache_read_tokens=9000,
            cache_creation_tokens=9000,
            output_tokens=9000,
        ),
    ]
    normal = [
        turn(
            "claude-sonnet-4-6",
            FRESH,
            msg_id="agy-normal",
            input_tokens=500,
            output_tokens=100,
        )
    ]
    return "21-antigravity", {
        "proj/normal.jsonl": normal,
        "brain-a/.system_generated/logs/transcript.jsonl": transcript,
    }


def settings_change(ts_unix: float, previous: str, target: str) -> dict:
    """The line Antigravity writes when the user picks a model."""
    return {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "created_at": iso(ts_unix),
        "content": "<USER_SETTINGS_CHANGE>\nThe user changed setting "
        f"`Model Selection` from {previous} to {target}. No need to comment."
        "\n</USER_SETTINGS_CHANGE>",
    }


def fixture_32_antigravity_settings_model():
    """Planner lines that name no model take the latest selection earlier in
    their own transcript; a line's own model wins."""

    def planner(step_index: int, model: str | None = None) -> dict:
        line = planner_response(step_index, FRESH, input_tokens=1_000_000)
        if model is None:
            del line["model"]
        else:
            line["model"] = model
        return line

    selected = [
        planner(1),
        settings_change(FRESH, "None", "Gemini 4 Hydrogen (Medium)"),
        planner(2),
        planner(3, "carbon"),
        planner(4),
        settings_change(FRESH, "Gemini 4 Hydrogen (Medium)", "Claude Opus 5.5 (High)"),
        planner(5),
        settings_change(FRESH, "Claude Opus 5.5 (High)", "None"),
        planner(6),
    ]
    return "32-antigravity-settings-model", {
        "brain-selected/.system_generated/logs/transcript.jsonl": selected,
        "brain-unselected/.system_generated/logs/transcript.jsonl": [planner(7)],
    }


# Fixtures whose directory is itself a layout root (Antigravity brain
# directories sit beside the slug directories, not inside one). The aggregate
# run walks corpus/ as a root, so these are checked per fixture only.
ROOT_LAYOUT_FIXTURES = {"21-antigravity", "32-antigravity-settings-model"}


CORPUS_COST_ARCHIVE = ROOT / "corpus" / "cost_archive"

# Each archive scenario is
#   (name, live_files, archive_files, expect_stderr, forbid_stderr).
# `live_files` maps a path relative to <scenario>/live/ to its entry list.
# `archive_files` maps a path relative to <scenario>/archive/ to a
# (entry_list, compressed) pair; compressed=False writes a plain .jsonl so a
# scenario can mix both inside one archive host directory.
# `expect_stderr` tokens MUST appear in stderr; `forbid_stderr` tokens MUST
# NOT. The forbid list is what pins "live roots stay silent about stray
# files" - without it, an impl that counts suffixes on every root passes.


def archive_turn(msg_id: str, ts_unix: float) -> dict:
    """One priced assistant turn: 1M input tokens of sonnet = $3.00 exactly."""
    return turn("claude-sonnet-4-5", ts_unix, msg_id=msg_id, input_tokens=1_000_000)


def cost_archive_01_archive_only():
    """A session that exists ONLY in the archive still contributes cost."""
    live = {"live-slug/live-session.jsonl": [archive_turn("live-1", FRESH)]}
    archive = {
        "chonkers/archived-slug/archived-session.jsonl.zst": (
            [archive_turn("archived-1", FRESH)],
            True,
        ),
    }
    return "01-archive-only", live, archive, [], []


def cost_archive_02_live_shadows_archive():
    """Same (slug, session_id) live and archived: the live file wins and the
    turn is counted once. The archive copy carries a DIFFERENT message id and
    a second turn, so double counting would show up as 2x the expected cost
    even though message-id dedup is per group."""
    live = {"shared-slug/shared-session.jsonl": [archive_turn("live-a", FRESH)]}
    archive = {
        "chonkers/shared-slug/shared-session.jsonl.zst": (
            [archive_turn("archive-a", FRESH), archive_turn("archive-b", FRESH)],
            True,
        ),
    }
    return "02-live-shadows-archive", live, archive, [], []


def cost_archive_03_two_hosts():
    """One archive root, two hostname subdirectories, both contribute."""
    live = {}
    archive = {
        "chonkers/host-slug/session-one.jsonl.zst": (
            [archive_turn("chonkers-1", FRESH)],
            True,
        ),
        "llamabox/host-slug/session-two.jsonl.zst": (
            [archive_turn("llamabox-1", FRESH)],
            True,
        ),
    }
    return "03-two-hosts", live, archive, [], []


def cost_archive_04_subagent():
    """A compressed subagent transcript under an archived session."""
    live = {}
    archive = {
        "chonkers/sub-slug/sub-session.jsonl.zst": (
            [archive_turn("parent-1", FRESH)],
            True,
        ),
        "chonkers/sub-slug/sub-session/subagents/agent-aaa.jsonl.zst": (
            [archive_turn("agent-1", FRESH)],
            True,
        ),
    }
    return "04-subagent", live, archive, [], []


def cost_archive_05_corrupt():
    """A .jsonl.zst that is not a zstd frame is skipped with one stderr line;
    the sibling good archive file still counts."""
    live = {}
    archive = {
        "chonkers/corrupt-slug/good-session.jsonl.zst": (
            [archive_turn("good-1", FRESH)],
            True,
        ),
    }
    return (
        "05-corrupt",
        live,
        archive,
        ["walker: unreadable archive file, skipping:"],
        [],
    )


def cost_archive_06_unrelated_suffix():
    """An archive host root reports its skipped count once on stderr; a LIVE
    root with the same kind of stray files stays silent.

    Both sides get exactly two stray files, so the only way to pass is to
    count archive-expanded roots and not live ones: an impl that counts every
    root reports 4 (or emits two lines), and an impl that counts none reports
    nothing at all.
    """
    live = {"suffix-slug/live-session.jsonl": [archive_turn("live-1", FRESH)]}
    archive = {
        "chonkers/suffix-slug/kept-session.jsonl.zst": (
            [archive_turn("kept-1", FRESH)],
            True,
        ),
    }
    return (
        "06-unrelated-suffix",
        live,
        archive,
        ["skipped 2 files with an unrecognized suffix"],
        ["live: skipped", "skipped 4 files with an unrecognized suffix"],
    )


COST_ARCHIVE_SCENARIOS = [
    cost_archive_01_archive_only,
    cost_archive_02_live_shadows_archive,
    cost_archive_03_two_hosts,
    cost_archive_04_subagent,
    cost_archive_05_corrupt,
    cost_archive_06_unrelated_suffix,
]


def fixture_22_long_model_ids():
    """Model ids over 256 bytes price by the same rules as short ones: the
    first has no family word and takes the default (sonnet) rate; the second
    hides an upper-case Opus 5.5 marker behind a long prefix, so a port that
    mishandles case folding of long ids misprices it."""
    slug = "22-long-model-ids"
    sid = "longmodel"
    turns = [
        turn(
            "Unknown-Long-Model-" + "A" * 300,
            FRESH,
            msg_id="long1",
            input_tokens=1000,
            output_tokens=500,
            cache_read=10000,
            cache_write=2000,
        ),
        turn(
            "X" * 280 + "-OPUS-5-5",
            FRESH + 1,
            msg_id="long2",
            input_tokens=1000,
            output_tokens=500,
            cache_read=10000,
            cache_write=2000,
        ),
    ]
    return slug, {f"{sid}.jsonl": turns}


def fixture_23_serde_private_keys():
    """SPEC "Lenient per-field parsing": an object is never a string or a
    count, even when its only member is serde_json's private RawValue or
    Number name, whose JSON-tree reader replaces such an object with the text
    inside it. Role objects skip the turn, model objects price at the default
    (sonnet) rate, id objects do not dedup, and count objects count 0; valid
    and invalid inner text alike never fail the line."""
    slug = "23-serde-private-keys"
    sid = "privatekeys"
    raw_key = "$serde_json::private::RawValue"
    number_key = "$serde_json::private::Number"
    magic = [
        {raw_key: '"assistant"'},
        {raw_key: "nope"},
        {number_key: "7"},
        {number_key: "nope"},
    ]

    def line(index: int, **message) -> dict:
        body = {
            "role": "assistant",
            "id": f"pk-{index}",
            "model": "claude-opus-4-7",
            "usage": {"input_tokens": 1000000},
        }
        body.update(message)
        return {"type": "assistant", "timestamp": iso(FRESH), "message": body}

    entries: list[dict | str] = []
    for value in magic:
        entries.append(line(len(entries), role=value))
    for value in [{raw_key: '"claude-opus-4-7"'}, *magic[1:]]:
        entries.append(line(len(entries), model=value))
    # A real turn claims "pk-dup"; turns whose id object holds that text
    # still count, because an object id is absent.
    entries.append(line(len(entries), id="pk-dup"))
    for value in [{raw_key: '"pk-dup"'}, {number_key: "7"}]:
        entries.append(line(len(entries), id=value))
    for key in (raw_key, number_key):
        entries.append(
            line(
                len(entries),
                usage={"input_tokens": {key: "1000000"}, "output_tokens": 1000},
            )
        )
    return slug, {f"{sid}.jsonl": entries}


def fixture_24_walk_order_parent_first():
    """SPEC "Dedup scope": the parent is walked before its subagents. Both
    hold "wo-shared" with different usage; the parent's copy is before the
    window start (trailing only) and claims the id, so the subagent's
    in-window copy is a duplicate. Walking the subagent first would count
    its copy in both buckets instead."""
    slug = "24-walk-order-parent-first"
    sid = "order"
    parent = [
        turn(
            "claude-opus-4-7",
            PRE_WIN,
            msg_id="wo-shared",
            input_tokens=1000,
            output_tokens=500,
        )
    ]
    subagent = [
        turn(
            "claude-opus-4-7",
            FRESH,
            msg_id="wo-shared",
            input_tokens=7000,
            output_tokens=3000,
        )
    ]
    # Listed subagent first: the reference walk must order by name, not by
    # the order this dict happens to hold.
    return slug, {
        f"{sid}/subagents/agent-acompact-x.jsonl": subagent,
        f"{sid}.jsonl": parent,
    }


def fixture_25_walk_order_subagent_names():
    """SPEC "Dedup scope": subagents are walked in ascending byte order of
    file name. "agent-B" sorts before "agent-a" by bytes, the opposite of a
    case-insensitive directory listing (NTFS, APFS), and each claims
    "wo-sub" with different usage, so only agent-B's copy counts."""
    slug = "25-walk-order-subagent-names"
    sid = "names"
    parent = [
        turn(
            "claude-sonnet-4-6",
            FRESH,
            msg_id="wo-parent",
            input_tokens=100,
            output_tokens=50,
        )
    ]

    def copy(input_tokens: int) -> list[dict]:
        return [
            turn(
                "claude-opus-4-7",
                FRESH,
                msg_id="wo-sub",
                input_tokens=input_tokens,
                output_tokens=1000,
            )
        ]

    return slug, {
        f"{sid}.jsonl": parent,
        f"{sid}/subagents/agent-a.jsonl": copy(9000),
        f"{sid}/subagents/agent-B.jsonl": copy(2000),
    }


def line_shape_turn(msg_id: str, input_tokens: int) -> dict:
    return turn(
        "claude-opus-4-7",
        FRESH,
        msg_id=msg_id,
        input_tokens=input_tokens,
        output_tokens=1000,
    )


def fixture_26_trailing_bytes():
    """SPEC "Line-level" rule 1: a complete turn followed by anything but
    whitespace is not a JSON line. Each malformed copy is skipped without
    claiming its id, so the valid copy after it counts."""
    slug = "26-trailing-bytes"
    sid = "trailing"
    return slug, {
        f"{sid}.jsonl": [
            json.dumps(line_shape_turn("tb-word", 9000)) + " xyz",
            line_shape_turn("tb-word", 1000),
            json.dumps(line_shape_turn("tb-brace", 9000)) + "}",
            line_shape_turn("tb-brace", 2000),
            json.dumps(line_shape_turn("tb-space", 3000)) + " \t ",
        ]
    }


def fixture_27_two_values():
    """SPEC "Line-level" rule 1: two JSON values on one line are skipped,
    and neither claims its id."""
    slug = "27-two-values"
    sid = "twovalues"
    return slug, {
        f"{sid}.jsonl": [
            json.dumps(line_shape_turn("tv-1", 9000)) + '{"x":1}',
            line_shape_turn("tv-1", 1000),
            json.dumps(line_shape_turn("tv-2", 9000))
            + json.dumps(line_shape_turn("tv-3", 9000)),
            line_shape_turn("tv-2", 2000),
            line_shape_turn("tv-3", 3000),
        ]
    }


def truncated(msg_id: str) -> Unterminated:
    """A turn cut off before the root's closing brace. "message" is the last
    key, so every field the turn needs precedes the cut."""
    text = json.dumps(line_shape_turn(msg_id, 9000))
    assert text.endswith("}}}")
    return Unterminated(text[:-1])


def fixture_28_truncated_final_line():
    """SPEC "Line-level" rule 1: a final line cut off before its closing
    brace (no trailing newline) is skipped even though every field it needs
    precedes the cut. The parent's cut line has an id of its own, so it
    fails on acceptance alone; agent-x's cut copy of "tr-cut" must not claim
    the id, so agent-y's valid copy (walked after it) counts."""
    slug = "28-truncated-final-line"
    sid = "truncated"
    return slug, {
        f"{sid}.jsonl": [line_shape_turn("tr-good", 500), truncated("tr-alone")],
        f"{sid}/subagents/agent-x.jsonl": [truncated("tr-cut")],
        f"{sid}/subagents/agent-y.jsonl": [line_shape_turn("tr-cut", 1000)],
    }


INVALID_UTF8_MARKER = "INVALID-UTF8-MARKER"


def invalid_utf8_line(entry: dict) -> bytes:
    """`entry` with a top-level string field holding a lone 0xE9 byte (Latin-1
    e-acute), which is not valid UTF-8."""
    text = json.dumps({"cwd": INVALID_UTF8_MARKER, **entry})
    return text.encode("utf-8").replace(INVALID_UTF8_MARKER.encode(), b"caf\xe9")


def fixture_29_invalid_utf8_string():
    """SPEC "Line-level" rule 1: a complete turn whose string holds an
    invalid UTF-8 byte is skipped, and the valid copy after it counts."""
    slug = "29-invalid-utf8-string"
    sid = "badbytes"
    return slug, {
        f"{sid}.jsonl": [
            invalid_utf8_line(line_shape_turn("iu-1", 9000)),
            line_shape_turn("iu-1", 1000),
        ]
    }


def fixture_30_case_sensitive_keys():
    """SPEC "Line-level": keys match case-sensitively. Case variants of
    message, usage, a token field, timestamp and type are unknown keys, so
    those lines count $0, and a message holding both "model" and "Model"
    prices by "model" (Opus 5.5, not the default row)."""
    slug = "30-case-sensitive-keys"
    sid = "casekeys"
    usage = {"input_tokens": 1000000, "output_tokens": 1000}
    message = {"role": "assistant", "model": "claude-opus-4-7", "usage": usage}
    timestamp = iso(FRESH)
    return slug, {
        f"{sid}.jsonl": [
            {
                "type": "assistant",
                "timestamp": timestamp,
                "Message": {**message, "id": "ck-message"},
            },
            {
                "type": "assistant",
                "timestamp": timestamp,
                "message": {
                    "role": "assistant",
                    "id": "ck-usage",
                    "model": "claude-opus-4-7",
                    "Usage": usage,
                },
            },
            {
                "type": "assistant",
                "timestamp": timestamp,
                "message": {
                    **message,
                    "id": "ck-input",
                    "usage": {"INPUT_TOKENS": 1000000},
                },
            },
            {
                "type": "assistant",
                "TIMESTAMP": timestamp,
                "message": {**message, "id": "ck-timestamp"},
            },
            {
                "Type": "PLANNER_RESPONSE",
                "step_index": 1,
                "created_at": timestamp,
                "model": "carbon",
                "input_tokens": 1000000,
            },
            {
                "type": "assistant",
                "timestamp": timestamp,
                "message": {
                    "role": "assistant",
                    "id": "ck-model",
                    "model": "claude-opus-5-5",
                    "Model": "x",
                    "usage": usage,
                },
            },
        ]
    }


FIXTURES = [
    fixture_01_single_parent,
    fixture_02_parent_acompact,
    fixture_03_malformed_lines,
    fixture_04_empty,
    fixture_05_out_of_range,
    fixture_06_period_only,
    fixture_07_unknown_model,
    fixture_08_web_search,
    fixture_09_dirty_ladder,
    fixture_10_iso_variants,
    fixture_11_byte_edges,
    fixture_12_wrong_typed_usage,
    fixture_13_fable,
    fixture_14_mythos,
    fixture_15_sonnet5,
    fixture_17_sonnet45_noncollision,
    fixture_18_price_rows,
    fixture_19_cache_write_ttl,
    fixture_20_haiku55_tiers,
    fixture_21_antigravity,
    fixture_22_long_model_ids,
    fixture_23_serde_private_keys,
    fixture_24_walk_order_parent_first,
    fixture_25_walk_order_subagent_names,
    fixture_26_trailing_bytes,
    fixture_27_two_values,
    fixture_28_truncated_final_line,
    fixture_29_invalid_utf8_string,
    fixture_30_case_sensitive_keys,
    fixture_31_opus_sonnet_56,
    fixture_32_antigravity_settings_model,
]


def walk_order_key(relative: str) -> tuple[int, bytes]:
    """SPEC "Dedup scope": parent transcripts first, then subagents in
    ascending byte order of their logical file name (without `.zst`).
    sorted() is stable, so parents keep their listed order."""
    if "/subagents/" not in relative:
        return 0, b""
    name = relative.rsplit("/", 1)[-1]
    return 1, name.removesuffix(".zst").encode("utf-8")


def reject_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def json_line(text: str):
    """SPEC "Line-level" rule 1: exactly one JSON value with only JSON
    whitespace around it. json.loads already rejects trailing data and
    allows only space, tab, CR and LF around the value; NaN and Infinity
    are Python extensions, rejected here."""
    return json.loads(text, parse_constant=reject_constant)


def walk_group(files: dict[str, list]) -> tuple[float, float]:
    """Reference walk: matches the spec exactly."""
    trailing = window = 0.0
    seen_ids: set[str] = set()
    for relative in sorted(files, key=walk_order_key):
        selected_model = ""
        for entry in files[relative]:
            if isinstance(entry, bytes):
                continue  # invalid-UTF-8 rung: skipped by every impl
            if isinstance(entry, str):
                try:
                    entry = json_line(entry)
                except ValueError:
                    continue  # not exactly one JSON value (SPEC rule 1)
            if not isinstance(entry, dict):
                continue  # non-object root (e.g., JSON array)
            selected_model = antigravity_selected_model(entry) or selected_model
            if entry.get("type") == "PLANNER_RESPONSE":
                entry = apply_selected_model(
                    normalize_antigravity(entry), selected_model
                )
            msg = entry.get("message") or {}
            if not isinstance(msg, dict):
                continue  # message is a bare string / wrong type
            if msg.get("role") != "assistant":
                continue
            mid = msg.get("id")
            # Non-string ids behave as absent (SPEC lenient parsing): the
            # turn is counted but does not participate in dedup.
            if isinstance(mid, str) and mid:
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
            ts_str = entry.get("timestamp")
            if not ts_str or not isinstance(ts_str, str):
                continue
            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                continue
            earliest = min(period_cutoff, WIN_START_UNIX)
            if ts < earliest:
                continue
            usage = msg.get("usage")
            if not isinstance(usage, dict):
                usage = {}  # wrong-shaped usage prices as zero everywhere
            model = msg.get("model")
            if not isinstance(model, str):
                model = ""  # wrong-typed model behaves as absent -> sonnet
            c = cost_for(usage, model)
            if ts >= period_cutoff:
                trailing += c
            if ts >= WIN_START_UNIX:
                window += c
    return trailing, window


def main():
    CORPUS.mkdir(parents=True, exist_ok=True)

    # Build first so we know which cost-fixture slug dirs we own, then wipe
    # ONLY those (so a removed fixture still takes effect). shared/corpus/ is
    # shared with the beacons/, events/, search/, and multi_root/ trees — each
    # owned by its own generator or hand-maintained — so wiping the whole tree
    # here would destroy them. The sibling generators each wipe only their own
    # subdir; mirror that.
    built = [build() for build in FIXTURES]
    for slug, _files in built:
        slug_dir = CORPUS / slug
        if slug_dir.exists():
            for p in sorted(slug_dir.rglob("*"), reverse=True):
                if p.is_file():
                    p.unlink()
                elif p.is_dir():
                    p.rmdir()
            slug_dir.rmdir()

    expected = {
        "_meta": {
            "now_unix": NOW_UNIX,
            "period_seconds": PERIOD_SECONDS,
            "win_start_unix": WIN_START_UNIX,
            "note": "Generated by generate_corpus.py. Do not hand-edit.",
        },
        "_aggregate": None,  # filled in below
        "fixtures": {},
    }

    agg_t = agg_w = 0.0
    file_count = 0
    for slug, files in built:
        slug_dir = CORPUS / slug
        for rel, entries in files.items():
            target = slug_dir / rel
            write_jsonl(target, entries)
            file_count += 1
        t, w = walk_group(files)
        expected["fixtures"][slug] = {
            "trailing_usd": round(t, 6),
            "window_usd": round(w, 6),
            "files": sorted(files.keys()),
        }
        if slug in ROOT_LAYOUT_FIXTURES:
            expected["fixtures"][slug]["root_layout"] = True
            file_count -= len(files)
            continue
        agg_t += t
        agg_w += w

    expected["_aggregate"] = {
        "trailing_usd": round(agg_t, 6),
        "window_usd": round(agg_w, 6),
        "files_walked_min": file_count,  # may be lower if any are mtime-pruned
        "groups": len(FIXTURES) - len(ROOT_LAYOUT_FIXTURES),
    }

    with open(EXPECTED_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(expected, f, indent=2)
        f.write("\n")

    # Archive scenarios live in their own sibling tree so the cost-fixture
    # wipe above cannot touch them and vice versa.
    if CORPUS_COST_ARCHIVE.exists():
        for path in sorted(CORPUS_COST_ARCHIVE.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            else:
                path.rmdir()
        CORPUS_COST_ARCHIVE.rmdir()

    archive_expected = {
        "_meta": {
            "now_unix": NOW_UNIX,
            "period_seconds": PERIOD_SECONDS,
            "win_start_unix": WIN_START_UNIX,
            "note": "Generated by generate_corpus.py. Do not hand-edit.",
        },
        "scenarios": {},
    }
    for build in COST_ARCHIVE_SCENARIOS:
        name, live_files, archive_files, expect_stderr, forbid_stderr = build()
        scenario_dir = CORPUS_COST_ARCHIVE / name
        counted: dict[str, list] = {}
        # An empty live root must still exist on disk: a nonexistent primary
        # is the empty-fleet case and would change the resolved root list.
        (scenario_dir / "live").mkdir(parents=True, exist_ok=True)
        for rel, entries in live_files.items():
            write_jsonl(scenario_dir / "live" / rel, entries)
            counted[f"live/{rel}"] = entries
        for rel, (entries, compressed) in archive_files.items():
            target = scenario_dir / "archive" / rel
            if compressed:
                write_jsonl_zst(target, entries)
            else:
                write_jsonl(target, entries)
            counted[f"archive/{rel}"] = entries
        # Scenario-specific extra files that carry no countable cost.
        if name == "05-corrupt":
            broken = (
                scenario_dir
                / "archive"
                / "chonkers"
                / "corrupt-slug"
                / "broken-session.jsonl.zst"
            )
            broken.parent.mkdir(parents=True, exist_ok=True)
            broken.write_bytes(b"this is not a zstd frame")
        if name == "06-unrelated-suffix":
            # Two strays on each side. The archive root must report "skipped
            # 2"; the live root must report nothing.
            for slug_dir in (
                scenario_dir / "archive" / "chonkers" / "suffix-slug",
                scenario_dir / "live" / "suffix-slug",
            ):
                slug_dir.mkdir(parents=True, exist_ok=True)
                (slug_dir / "ignored.jsonl.gz").write_bytes(b"\x1f\x8b")
                (slug_dir / "notes.txt").write_bytes("ignored\n".encode("utf-8"))
        # 02 counts the live file only; every other scenario counts all files.
        if name == "02-live-shadows-archive":
            counted = {k: v for k, v in counted.items() if k.startswith("live/")}
        trailing, window = walk_group(counted)
        archive_expected["scenarios"][name] = {
            "trailing_usd": round(trailing, 6),
            "window_usd": round(window, 6),
            "expect_stderr": expect_stderr,
            "forbid_stderr": forbid_stderr,
        }

    (CORPUS_COST_ARCHIVE / "expected.json").write_bytes(
        (json.dumps(archive_expected, indent=2) + "\n").encode("utf-8")
    )
    archive_sub_dir = ROOT / "corpus" / "archive_subcommands"
    if archive_sub_dir.exists():
        for path in sorted(archive_sub_dir.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        archive_sub_dir.rmdir()
    live_sub = archive_sub_dir / "live" / "my-slug"
    live_sub_sub = live_sub / "my-sess" / "subagents"
    live_sub_sub.mkdir(parents=True, exist_ok=True)
    archive_sub_host = archive_sub_dir / "archive" / "host1" / "my-slug"
    archive_sub_subagents = archive_sub_host / "my-sess" / "subagents"
    archive_sub_subagents.mkdir(parents=True, exist_ok=True)

    parent_payload = json.dumps(
        {
            "timestamp": "2026-03-20T10:00:00Z",
            "message": {
                "role": "user",
                "content": "target pattern in parent",
            },
            "costUSD": 0.01,
        }
    )
    subagent_payload = json.dumps(
        {
            "timestamp": "2026-03-20T10:05:00Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": 'target pattern in subagent <progress-beacon>{"version":"1.0.0","operation":"test","status":"in_progress","begin_eta":200,"actual_elapsed":100}</progress-beacon>',
                    },
                ],
            },
            "costUSD": 0.02,
        }
    )

    (live_sub / "my-sess.jsonl").write_bytes((parent_payload + "\n").encode("utf-8"))
    (live_sub_sub / "agent-sub1.jsonl").write_bytes(
        (subagent_payload + "\n").encode("utf-8")
    )
    write_jsonl_zst(archive_sub_host / "my-sess.jsonl.zst", [parent_payload])
    write_jsonl_zst(archive_sub_subagents / "agent-sub1.jsonl.zst", [subagent_payload])
    (archive_sub_host / "ignored.xyz").write_bytes("skip me\n".encode("utf-8"))

    print(f"Wrote cost archive scenarios under {CORPUS_COST_ARCHIVE}")

    print(f"Wrote {file_count} fixture files under {CORPUS}")
    print(f"Wrote {EXPECTED_PATH}")
    print(f"Aggregate: trailing=${agg_t:.6f}  window=${agg_w:.6f}")


if __name__ == "__main__":
    main()
