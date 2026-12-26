r"""Single Python price model shared by the fixture generators.

Mirrors SPEC.md "Pricing" and statusline_lib.cost (the code wins where the
two disagree). Per-MTok rates are (input, output, cache_read_multiplier).
Model ids are lowercased and matched as ASCII (SPEC "Pricing"): only ASCII
letters fold and `\d` and `\s` are ASCII-only. Like the native matchers,
`$` matches at the end of the id or just before one final LF.
"""

from __future__ import annotations

import re

WEB_SEARCH_COST_USD = 0.01
CACHE_READ_MULTIPLIER = 0.1
WRITE_MULTIPLIER_5M = 1.25
WRITE_MULTIPLIER_1H = 2.0
HAIKU_5_5_TIER_TOKENS = 100_000
HAIKU_5_5_HIGH_ROW = (0.50, 2.50, CACHE_READ_MULTIPLIER)

FAMILY_RATES = {
    "fable": (10.0, 50.0),
    "opus": (5.0, 25.0),
    "sonnet": (3.0, 15.0),
    "haiku": (1.0, 5.0),
}

ASCII_LOWERCASE = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
)


def ascii_lower(model_id: str) -> str:
    """Fold ASCII letters only, as every implementation does."""
    return (model_id or "").translate(ASCII_LOWERCASE)


def ascii_pattern(source: str) -> re.Pattern[str]:
    return re.compile(source, re.ASCII)


HAIKU_5_5_PATTERN = ascii_pattern(r"haiku-5[-.]5")

# First match wins; "sonnet-5" does not match "claude-sonnet-4-5".
VERSION_PRICES = (
    (ascii_pattern(r"(fable|mythos)-5[-.]2"), 8.0, 40.0, 0.025),
    (ascii_pattern(r"(fable|mythos)-5[-.]1"), 10.0, 50.0, 0.025),
    (ascii_pattern(r"opus-5[-.][56]"), 4.0, 20.0, 0.05),
    (
        ascii_pattern(
            r"opus-4(?:[-.]1)?(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?"
            r"(?:-(?:thinking|low|medium|high))?(?:\[|$)"
        ),
        15.0,
        75.0,
        CACHE_READ_MULTIPLIER,
    ),
    (ascii_pattern(r"sonnet-5[-.][56]"), 2.0, 10.0, 0.05),
    (ascii_pattern(r"sonnet-5(?:-|\[|$)"), 2.0, 10.0, CACHE_READ_MULTIPLIER),
    (HAIKU_5_5_PATTERN, 0.10, 0.50, CACHE_READ_MULTIPLIER),
    (ascii_pattern(r"haiku-3-5|3-5-haiku"), 0.8, 4.0, CACHE_READ_MULTIPLIER),
    (ascii_pattern(r"carbon"), 8.0, 40.0, CACHE_READ_MULTIPLIER),
    (
        ascii_pattern(r"neon|orchestrator|gemini[\s-]*(?:\d+(?:\.\d+)?[\s-]*)?pro"),
        3.0,
        15.0,
        CACHE_READ_MULTIPLIER,
    ),
    (ascii_pattern(r"argon"), 2.0, 10.0, CACHE_READ_MULTIPLIER),
    (ascii_pattern(r"hydrogen|flash"), 0.50, 2.50, CACHE_READ_MULTIPLIER),
)

POOL_SUBSTRINGS = (
    ("3p", ("claude", "opus", "sonnet", "haiku", "fable", "mythos")),
    (
        "gemini",
        ("gemini", "orchestrator", "carbon", "neon", "argon", "hydrogen", "flash"),
    ),
)


def as_int(value) -> int:
    """SPEC "Lenient per-field parsing": numbers truncate toward zero and count
    iff they land in [0, 2^64); everything else prices as zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    try:
        whole = int(value)
    except (OverflowError, ValueError):
        return 0
    return whole if 0 <= whole < 2**64 else 0


def _cache_creation_split(usage: dict) -> tuple[int, int]:
    creation = usage.get("cache_creation")
    if not isinstance(creation, dict):
        return 0, 0
    return (
        as_int(creation.get("ephemeral_5m_input_tokens")),
        as_int(creation.get("ephemeral_1h_input_tokens")),
    )


def prompt_tokens(usage: dict) -> int:
    """Input + cache read + cache write; output never counts."""
    if not usage:
        return 0
    five_minute, one_hour = _cache_creation_split(usage)
    write = as_int(usage.get("cache_creation_input_tokens")) or (five_minute + one_hour)
    return (
        as_int(usage.get("input_tokens"))
        + as_int(usage.get("cache_read_input_tokens"))
        + write
    )


def price_row(model_id: str, usage: dict | None = None) -> tuple[float, float, float]:
    """(input_per_mtok, output_per_mtok, cache_read_multiplier) for a model."""
    name = ascii_lower(model_id)
    if HAIKU_5_5_PATTERN.search(name) and prompt_tokens(usage or {}) > (
        HAIKU_5_5_TIER_TOKENS
    ):
        return HAIKU_5_5_HIGH_ROW
    for pattern, input_rate, output_rate, read_multiplier in VERSION_PRICES:
        if pattern.search(name):
            return input_rate, output_rate, read_multiplier
    if "fable" in name or "mythos" in name:
        family = "fable"
    elif "opus" in name:
        family = "opus"
    elif "haiku" in name:
        family = "haiku"
    else:
        family = "sonnet"
    input_rate, output_rate = FAMILY_RATES[family]
    return input_rate, output_rate, CACHE_READ_MULTIPLIER


def _write_cost(usage: dict, input_rate: float) -> float:
    five_minute, one_hour = _cache_creation_split(usage)
    if five_minute or one_hour:
        weighted = five_minute * WRITE_MULTIPLIER_5M + one_hour * WRITE_MULTIPLIER_1H
    else:
        weighted = (
            as_int(usage.get("cache_creation_input_tokens")) * WRITE_MULTIPLIER_5M
        )
    return weighted * input_rate / 1_000_000.0


def cost_for(usage: dict, model_id: str) -> float:
    input_rate, output_rate, read_multiplier = price_row(model_id, usage)
    server_tool_use = usage.get("server_tool_use")
    web_searches = (
        as_int(server_tool_use.get("web_search_requests"))
        if isinstance(server_tool_use, dict)
        else 0
    )
    token_cost = (
        as_int(usage.get("input_tokens")) * input_rate
        + as_int(usage.get("cache_read_input_tokens")) * (input_rate * read_multiplier)
        + as_int(usage.get("output_tokens")) * output_rate
    ) / 1_000_000.0 + _write_cost(usage, input_rate)
    return token_cost + web_searches * WEB_SEARCH_COST_USD


def antigravity_step_id(step_index) -> str | None:
    """SPEC "Antigravity lines": a JSON integer that fits a signed or unsigned
    64-bit value renders in decimal and a string renders as its text; floats,
    booleans, null, arrays, objects and wider integers give no id."""
    if isinstance(step_index, str):
        return f"agy-step:{step_index}"
    if isinstance(step_index, bool) or not isinstance(step_index, int):
        return None
    if -(2**63) <= step_index < 2**64:
        return f"agy-step:{step_index}"
    return None


SETTINGS_CHANGE_TAG = "<USER_SETTINGS_CHANGE>"
MODEL_SELECTION_NOTICE = "The user changed setting `Model Selection` from "
ASCII_WHITESPACE = " \t\n\r\f\v"
MODEL_NAME_SEPARATORS = ascii_pattern(r"[\s()]+")


def antigravity_selected_model(entry) -> str:
    """SPEC "Antigravity model selection": the model id a settings-change line
    selects ("Gemini 4 Neon (High)" is "gemini-4-neon-high"), else ""."""
    if not isinstance(entry, dict) or entry.get("type") != "USER_INPUT":
        return ""
    content = entry.get("content")
    if not isinstance(content, str) or SETTINGS_CHANGE_TAG not in content:
        return ""
    change = content.partition(MODEL_SELECTION_NOTICE)[2]
    target = change.partition(" to ")[2].partition("\n")[0].partition(". ")[0]
    target = target.strip(ASCII_WHITESPACE).removesuffix(".")
    if target == "None":
        return ""
    words = MODEL_NAME_SEPARATORS.split(ascii_lower(target))
    return "-".join(word for word in words if word)


def apply_selected_model(turn: dict, selected_model: str) -> dict:
    """Give a normalized planner turn that names no model the selected one."""
    message = turn["message"]
    model = message.get("model")
    if selected_model and not (isinstance(model, str) and model):
        message["model"] = selected_model
    return turn


def normalize_antigravity(entry: dict) -> dict:
    """Turn a PLANNER_RESPONSE line into the Claude assistant-turn shape."""
    return {
        "timestamp": entry.get("created_at"),
        "message": {
            "role": "assistant",
            "id": antigravity_step_id(entry.get("step_index")),
            "model": entry.get("model"),
            "usage": {
                "input_tokens": as_int(entry.get("input_tokens")),
                "cache_read_input_tokens": as_int(entry.get("cache_read_tokens")),
                "cache_creation_input_tokens": as_int(
                    entry.get("cache_creation_tokens")
                ),
                "output_tokens": as_int(entry.get("output_tokens")),
            },
        },
    }


def pool_for_model(model_id: str) -> str:
    """Quota pool ("3p", "gemini") by ASCII case-insensitive substring, else ""."""
    name = ascii_lower(model_id)
    for pool, substrings in POOL_SUBSTRINGS:
        if any(substring in name for substring in substrings):
            return pool
    return ""
