use std::sync::LazyLock;

use regex::Regex;
use serde::{Deserialize, Deserializer};

const WEB_SEARCH_COST_USD: f64 = 0.01;
const CACHE_READ_MULTIPLIER: f64 = 0.10;
const WRITE_MULTIPLIER_5M: f64 = 1.25;
const WRITE_MULTIPLIER_1H: f64 = 2.0;
const HAIKU_TIER_TOKENS: u64 = 100_000;

static OPUS_FOUR: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"opus-4(?:-1)?(?:[-@][0-9]{8})?(?:-v[0-9]+(?::[0-9]+)?)?(?:\[|\n?\z)")
        .expect("Opus 4 pattern")
});
static SONNET_FIVE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"sonnet-5(?:-|\[|\n?\z)").expect("Sonnet 5 pattern"));
static GEMINI_PRO: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"gemini[- \t\n\r\x0b\x0c]*(?:[0-9]+(?:\.[0-9]+)?[- \t\n\r\x0b\x0c]*)?pro")
        .expect("Gemini Pro pattern")
});

#[derive(Debug, PartialEq)]
pub struct PriceRow {
    pub input_rate: f64,
    pub output_rate: f64,
    pub cache_read_multiplier: f64,
}

#[derive(Deserialize, Default)]
pub struct Usage {
    #[serde(default, deserialize_with = "lenient_count")]
    pub input_tokens: u64,
    #[serde(default, deserialize_with = "lenient_count")]
    pub output_tokens: u64,
    #[serde(default, deserialize_with = "lenient_count")]
    pub cache_read_input_tokens: u64,
    #[serde(default, deserialize_with = "lenient_count")]
    pub cache_creation_input_tokens: u64,
    #[serde(default, deserialize_with = "lenient_object")]
    cache_creation: CacheCreation,
    #[serde(default, deserialize_with = "lenient_object")]
    server_tool_use: ServerToolUse,
}

#[derive(Deserialize, Default)]
struct CacheCreation {
    #[serde(default, deserialize_with = "lenient_count")]
    ephemeral_5m_input_tokens: u64,
    #[serde(default, deserialize_with = "lenient_count")]
    ephemeral_1h_input_tokens: u64,
}

#[derive(Deserialize, Default)]
struct ServerToolUse {
    #[serde(default, deserialize_with = "lenient_count")]
    web_search_requests: u64,
}

pub(crate) fn lenient_object<'de, D, T>(deserializer: D) -> Result<T, D::Error>
where
    D: Deserializer<'de>,
    T: serde::de::DeserializeOwned + Default,
{
    let value = serde_json::Value::deserialize(deserializer)?;
    if value.is_object() {
        Ok(T::deserialize(value).unwrap_or_default())
    } else {
        Ok(T::default())
    }
}

/// Usage from an already-parsed `usage` member; non-objects count as zero.
pub(crate) fn lenient_usage(value: serde_json::Value) -> Usage {
    if value.is_object() {
        Usage::deserialize(value).unwrap_or_default()
    } else {
        Usage::default()
    }
}

/// A JSON number in [0, 2^64) is truncated; other values count as zero.
pub(crate) fn lenient_count<'de, D: Deserializer<'de>>(deserializer: D) -> Result<u64, D::Error> {
    serde_json::Value::deserialize(deserializer).map(coerce_count)
}

pub(crate) fn coerce_count(value: serde_json::Value) -> u64 {
    value.as_u64().unwrap_or_else(|| {
        value
            .as_f64()
            .filter(|number| (0.0..18_446_744_073_709_551_616.0).contains(number))
            .map_or(0, |number| number as u64)
    })
}

fn prompt_tokens(usage: &Usage) -> u64 {
    let writes = if usage.cache_creation_input_tokens != 0 {
        usage.cache_creation_input_tokens
    } else {
        usage
            .cache_creation
            .ephemeral_5m_input_tokens
            .saturating_add(usage.cache_creation.ephemeral_1h_input_tokens)
    };
    usage
        .input_tokens
        .saturating_add(usage.cache_read_input_tokens)
        .saturating_add(writes)
}

/// The first matching row in SPEC.md wins, including matches within aliases.
pub fn price_row(model: &str, prompt_tokens: u64) -> PriceRow {
    let model = model.to_ascii_lowercase();
    let contains_any = |needles: &[&str]| needles.iter().any(|needle| model.contains(needle));
    let haiku_five_five = contains_any(&["haiku-5-5", "haiku-5.5"]);
    let (input_rate, output_rate, cache_read_multiplier) =
        if haiku_five_five && prompt_tokens > HAIKU_TIER_TOKENS {
            (0.50, 2.50, CACHE_READ_MULTIPLIER)
        } else if contains_any(&["fable-5-2", "fable-5.2", "mythos-5-2", "mythos-5.2"]) {
            (8.0, 40.0, 0.025)
        } else if contains_any(&["fable-5-1", "fable-5.1", "mythos-5-1", "mythos-5.1"]) {
            (10.0, 50.0, 0.025)
        } else if contains_any(&["opus-5-5", "opus-5.5"]) {
            (4.0, 20.0, 0.05)
        } else if model.contains("opus-4") && OPUS_FOUR.is_match(&model) {
            (15.0, 75.0, CACHE_READ_MULTIPLIER)
        } else if contains_any(&["sonnet-5-5", "sonnet-5.5"]) {
            (2.0, 10.0, 0.05)
        } else if model.contains("sonnet-5") && SONNET_FIVE.is_match(&model) {
            (2.0, 10.0, CACHE_READ_MULTIPLIER)
        } else if haiku_five_five {
            (0.10, 0.50, CACHE_READ_MULTIPLIER)
        } else if contains_any(&["haiku-3-5", "3-5-haiku"]) {
            (0.8, 4.0, CACHE_READ_MULTIPLIER)
        } else if model.contains("carbon") {
            (8.0, 40.0, CACHE_READ_MULTIPLIER)
        } else if contains_any(&["neon", "orchestrator"])
            || (model.contains("gemini") && GEMINI_PRO.is_match(&model))
        {
            (3.0, 15.0, CACHE_READ_MULTIPLIER)
        } else if model.contains("argon") {
            (2.0, 10.0, CACHE_READ_MULTIPLIER)
        } else if contains_any(&["hydrogen", "flash"]) {
            (0.50, 2.50, CACHE_READ_MULTIPLIER)
        } else if contains_any(&["fable", "mythos"]) {
            (10.0, 50.0, CACHE_READ_MULTIPLIER)
        } else if model.contains("opus") {
            (5.0, 25.0, CACHE_READ_MULTIPLIER)
        } else if model.contains("haiku") {
            (1.0, 5.0, CACHE_READ_MULTIPLIER)
        } else {
            (3.0, 15.0, CACHE_READ_MULTIPLIER)
        };
    PriceRow {
        input_rate,
        output_rate,
        cache_read_multiplier,
    }
}

pub fn cost_for(usage: &Usage, model: &str) -> f64 {
    let row = price_row(model, prompt_tokens(usage));
    let five_minute = usage.cache_creation.ephemeral_5m_input_tokens;
    let one_hour = usage.cache_creation.ephemeral_1h_input_tokens;
    let weighted_writes = if five_minute != 0 || one_hour != 0 {
        five_minute as f64 * WRITE_MULTIPLIER_5M + one_hour as f64 * WRITE_MULTIPLIER_1H
    } else {
        usage.cache_creation_input_tokens as f64 * WRITE_MULTIPLIER_5M
    };
    let token_cost = (usage.input_tokens as f64 * row.input_rate
        + usage.cache_read_input_tokens as f64 * (row.input_rate * row.cache_read_multiplier)
        + usage.output_tokens as f64 * row.output_rate)
        / 1_000_000.0
        + weighted_writes * row.input_rate / 1_000_000.0;
    token_cost + usage.server_tool_use.web_search_requests as f64 * WEB_SEARCH_COST_USD
}

#[cfg(test)]
#[path = "pricing_tests.rs"]
mod tests;
