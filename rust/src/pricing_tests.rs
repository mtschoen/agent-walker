#![cfg(test)]

use super::*;

#[test]
fn price_matchers_search_ascii_aliases_in_precedence_order() {
    for (model, prompt, expected) in [
        ("carbon CLAUDE-OPUS-5.5", 0, 4.0),
        ("fable-5-2 haiku-5.5", 100_001, 0.5),
        ("fable-5-2 haiku-5.5", 100_000, 8.0),
        ("haiku-5x haiku-5-5", 0, 0.1),
        ("haiku-5_5", 0, 1.0),
        ("fable-5.1", 0, 10.0),
        ("mythos-5-2", 0, 8.0),
        ("mythos", 0, 10.0),
        ("haiku-3-5", 0, 0.8),
        ("sonnet-5[1m]", 0, 2.0),
        ("sonnet-5-20260101", 0, 2.0),
        ("sonnet-50", 0, 3.0),
        ("sonnet-50 sonnet-5\n", 0, 2.0),
        ("sonnet-5.5", 0, 2.0),
        ("claude-opus-5.6", 0, 4.0),
        ("claude-opus-5-6-20261201", 0, 4.0),
        ("claude-opus-5-6[1m]", 0, 4.0),
        ("claude-sonnet-5.6", 0, 2.0),
        ("opus-4-5 opus-4\n", 0, 15.0),
        ("anthropic.claude-opus-4@20250514-v1:0", 0, 15.0),
        ("claude-opus-4-1-20250805-v2[1m]", 0, 15.0),
        ("claude-opus-4.1", 0, 15.0),
        ("claude-opus-4.1-thinking", 0, 15.0),
        ("claude-opus-4-thinking", 0, 15.0),
        ("claude-opus-4.5", 0, 5.0),
        ("claude-opus-4.10", 0, 5.0),
        ("claude-opus-4-thinkingx", 0, 5.0),
        ("claude-opus-4-1-5", 0, 5.0),
        ("claude-opus-4-202505141", 0, 5.0),
        ("claude-opus-4-v1:", 0, 5.0),
        ("claude-opus-4-v١", 0, 5.0),
        ("orchestrator-1 argon", 0, 3.0),
        ("gemini-3.5-pro argon", 0, 3.0),
        ("gemini--\u{b} 3 -pro argon", 0, 3.0),
        ("gemini-3.pro argon", 0, 2.0),
        ("gemini\u{a0}pro argon", 0, 2.0),
        ("gemini-٣-pro argon", 0, 2.0),
        ("hydrogen", 0, 0.5),
    ] {
        assert_eq!(price_row(model, prompt).input_rate, expected, "{model}");
    }
    assert_eq!(price_row("sonnet-5.5", 0).cache_read_multiplier, 0.05);
    for model in [
        "claude-opus-5.6",
        "claude-sonnet-5.6",
        "claude-sonnet-5-6-20261201",
        "claude-sonnet-5-6[1m]",
    ] {
        assert_eq!(price_row(model, 0).cache_read_multiplier, 0.05, "{model}");
    }
    assert_eq!(price_row("fable-5.1", 0).cache_read_multiplier, 0.025);
}

#[test]
fn prompt_counts_saturate_and_use_total_before_the_split() {
    let usage: Usage = serde_json::from_str(
        r#"{"input_tokens":1,"output_tokens":999999,"cache_read_input_tokens":2,
            "cache_creation":{"ephemeral_5m_input_tokens":4,"ephemeral_1h_input_tokens":8}}"#,
    )
    .unwrap();
    assert_eq!(prompt_tokens(&usage), 15);
    assert_eq!(
        prompt_tokens(&Usage {
            cache_creation_input_tokens: 16,
            ..usage
        }),
        19
    );

    for json in [
        r#"{"input_tokens":18446744073709551615,"cache_read_input_tokens":1}"#,
        r#"{"cache_creation":{"ephemeral_5m_input_tokens":18446744073709551615,"ephemeral_1h_input_tokens":1}}"#,
    ] {
        let usage: Usage = serde_json::from_str(json).unwrap();
        assert_eq!(prompt_tokens(&usage), u64::MAX);
    }
}

#[test]
fn bad_usage_leaves_do_not_poison_other_fields() {
    let usage: Usage = serde_json::from_str(
        r#"{"input_tokens":1000000.9,"output_tokens":1e400,
            "cache_read_input_tokens":-5,"cache_creation_input_tokens":18446744073709551616,
            "cache_creation":[10,20],"server_tool_use":{"web_search_requests":true}}"#,
    )
    .unwrap();
    assert!((cost_for(&usage, "sonnet") - 3.0).abs() < 1e-9);

    let usage: Usage = serde_json::from_str(
        r#"{"cache_creation":{"ephemeral_5m_input_tokens":"8","ephemeral_1h_input_tokens":1000000,"other":9},
            "server_tool_use": "junk", "unknown": 7}"#,
    )
    .unwrap();
    assert!((cost_for(&usage, "sonnet") - 6.0).abs() < 1e-9);
}

#[test]
fn pricing_matches_reference_cost_rows() {
    let cases = [
        (
            "claude-fable-5-2",
            r#"{"input_tokens":1000,"cache_read_input_tokens":1000000,"output_tokens":1000}"#,
            0.248,
        ),
        (
            "claude-mythos-5.1",
            r#"{"cache_read_input_tokens":1000000}"#,
            0.25,
        ),
        (
            "claude-fable-5",
            r#"{"cache_read_input_tokens":1000000}"#,
            1.0,
        ),
        ("claude-opus-5-5", r#"{"input_tokens":1000000}"#, 4.0),
        (
            "claude-opus-5-5",
            r#"{"cache_read_input_tokens":1000000}"#,
            0.2,
        ),
        ("claude-opus-5-6", r#"{"input_tokens":1000000}"#, 4.0),
        (
            "claude-opus-5-6",
            r#"{"cache_read_input_tokens":1000000}"#,
            0.2,
        ),
        (
            "claude-opus-4-20250514",
            r#"{"input_tokens":1000000}"#,
            15.0,
        ),
        ("claude-opus-4-1", r#"{"input_tokens":1000000}"#, 15.0),
        ("claude-opus-4-1-v1:0", r#"{"input_tokens":1000000}"#, 15.0),
        ("claude-opus-4[1m]", r#"{"input_tokens":1000000}"#, 15.0),
        ("claude-opus-4-5", r#"{"input_tokens":1000000}"#, 5.0),
        ("claude-opus-4-8", r#"{"input_tokens":1000000}"#, 5.0),
        ("claude-sonnet-5", r#"{"input_tokens":1000000}"#, 2.0),
        (
            "claude-sonnet-5-5",
            r#"{"cache_read_input_tokens":1000000}"#,
            0.1,
        ),
        (
            "claude-sonnet-5-6",
            r#"{"cache_read_input_tokens":1000000}"#,
            0.1,
        ),
        ("claude-sonnet-4-5", r#"{"input_tokens":1000000}"#, 3.0),
        ("claude-haiku-5-5", r#"{"input_tokens":100000}"#, 0.01),
        ("claude-haiku-5-5", r#"{"input_tokens":100001}"#, 0.0500005),
        (
            "claude-haiku-5-5",
            r#"{"input_tokens":1,"cache_read_input_tokens":100000}"#,
            0.0050005,
        ),
        (
            "claude-3-5-haiku-20241022",
            r#"{"input_tokens":1000000}"#,
            0.8,
        ),
        ("claude-haiku-4-5", r#"{"input_tokens":1000000}"#, 1.0),
        ("carbon-1", r#"{"input_tokens":1000000}"#, 8.0),
        ("gemini-3.5-pro", r#"{"input_tokens":1000000}"#, 3.0),
        ("gemini 3 pro", r#"{"input_tokens":1000000}"#, 3.0),
        ("gemini-pro", r#"{"input_tokens":1000000}"#, 3.0),
        ("neon", r#"{"input_tokens":1000000}"#, 3.0),
        ("argon-2", r#"{"input_tokens":1000000}"#, 2.0),
        ("gemini-3-flash", r#"{"input_tokens":1000000}"#, 0.5),
        ("mystery-model", r#"{"input_tokens":1000000}"#, 3.0),
        (
            "claude-sonnet-4-6",
            r#"{"cache_creation":{"ephemeral_1h_input_tokens":1000000}}"#,
            6.0,
        ),
        (
            "claude-sonnet-4-6",
            r#"{"cache_creation":{"ephemeral_5m_input_tokens":1000000}}"#,
            3.75,
        ),
        (
            "claude-sonnet-4-6",
            r#"{"cache_creation_input_tokens":1000000}"#,
            3.75,
        ),
        (
            "claude-sonnet-4-6",
            r#"{"cache_creation_input_tokens":1000000,"cache_creation":{"ephemeral_1h_input_tokens":400000}}"#,
            2.4,
        ),
        (
            "claude-sonnet-4-6",
            r#"{"server_tool_use":{"web_search_requests":3}}"#,
            0.03,
        ),
    ];
    for (model, json, expected) in cases {
        let usage: Usage = serde_json::from_str(json).unwrap();
        let actual = cost_for(&usage, model);
        assert!(
            (actual - expected).abs() < 1e-9,
            "{model} {json}: {actual} != {expected}"
        );
    }
}

#[test]
fn cached_rows_match_the_uncached_matcher_on_both_sides_of_the_tier() {
    for model in ["claude-haiku-5-5", "claude-opus-4-1-20250805", "unknown"] {
        for prompt in [0, HAIKU_TIER_TOKENS, HAIKU_TIER_TOKENS + 1] {
            for _ in 0..2 {
                assert_eq!(
                    cached_price_row(model, prompt),
                    price_row(model, prompt),
                    "{model} {prompt}"
                );
            }
        }
    }
}

#[test]
fn model_strings_over_the_key_limit_are_priced_but_not_cached() {
    let at_limit = "x".repeat(MAXIMUM_CACHED_MODEL_BYTES - 4) + "opus";
    let over_limit = "y".repeat(MAXIMUM_CACHED_MODEL_BYTES - 3) + "opus";
    for model in [&at_limit, &over_limit] {
        assert_eq!(cached_price_row(model, 0), price_row(model, 0));
    }
    RATES.with(|cache| {
        assert!(cache.borrow().contains_key(&at_limit));
        assert!(!cache.borrow().contains_key(&over_limit));
    });
}

#[test]
fn models_past_the_cache_cap_are_still_priced_by_the_matcher() {
    // A fresh thread gets an empty thread-local cache whatever ran before.
    std::thread::spawn(|| {
        let families = [
            "claude-haiku-5-5",
            "claude-opus-4-1",
            "claude-sonnet-4",
            "unknown",
        ];
        let models: Vec<String> = (0..MAXIMUM_CACHED_MODELS + 64)
            .map(|index| format!("{}-{index}", families[index % families.len()]))
            .collect();
        // Twice, so the second pass reads every cached row and recomputes
        // every row the full cache refused.
        for _ in 0..2 {
            for model in &models {
                for prompt in [0, HAIKU_TIER_TOKENS + 1] {
                    assert_eq!(
                        cached_price_row(model, prompt),
                        price_row(model, prompt),
                        "{model} {prompt}"
                    );
                }
            }
        }
    })
    .join()
    .unwrap();
}
