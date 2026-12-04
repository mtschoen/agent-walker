use std::fmt;

use serde::de::{IgnoredAny, MapAccess, Visitor};
use serde::{Deserialize, Deserializer};
use serde_json::{value::RawValue, Value};

use crate::pricing::{coerce_count, lenient_object, Usage};

#[derive(Default)]
pub(crate) struct Turn {
    pub timestamp: Option<String>,
    pub message_id: Option<String>,
    pub model: Option<String>,
    pub usage: Usage,
    pub is_antigravity: bool,
}

#[derive(Deserialize)]
struct Message {
    #[serde(default, deserialize_with = "lenient_string")]
    role: Option<String>,
    #[serde(default, deserialize_with = "lenient_string")]
    id: Option<String>,
    #[serde(default, deserialize_with = "lenient_string")]
    model: Option<String>,
    #[serde(default, deserialize_with = "lenient_object")]
    usage: Usage,
}

fn string_value(value: Value) -> Option<String> {
    match value {
        Value::String(text) => Some(text),
        _ => None,
    }
}

fn lenient_string<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Option<String>, D::Error> {
    Value::deserialize(deserializer).map(string_value)
}

fn step_id(value: Value) -> Option<String> {
    match value {
        Value::String(text) => Some(format!("agy-step:{text}")),
        Value::Number(number) => {
            if let Some(whole) = number.as_i64() {
                Some(format!("agy-step:{whole}"))
            } else {
                number.as_u64().map(|whole| format!("agy-step:{whole}"))
            }
        }
        _ => None,
    }
}

#[derive(Deserialize)]
#[serde(field_identifier, rename_all = "snake_case")]
enum Field {
    Type,
    Timestamp,
    Message,
    CreatedAt,
    StepIndex,
    Model,
    InputTokens,
    OutputTokens,
    CacheReadTokens,
    CacheCreationTokens,
    #[serde(other)]
    Other,
}

struct AssistantTurn(Option<Turn>);

struct TurnVisitor;

impl<'de> Visitor<'de> for TurnVisitor {
    type Value = AssistantTurn;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("a transcript object")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut fields: M) -> Result<Self::Value, M::Error> {
        let mut claude_timestamp = None;
        let mut message: Option<&RawValue> = None;
        let mut planner = Turn::default();

        while let Some(field) = fields.next_key()? {
            match field {
                Field::Type => {
                    planner.is_antigravity =
                        fields.next_value::<Value>()?.as_str() == Some("PLANNER_RESPONSE");
                }
                Field::Timestamp => claude_timestamp = string_value(fields.next_value()?),
                Field::Message => message = Some(fields.next_value()?),
                Field::CreatedAt => planner.timestamp = string_value(fields.next_value()?),
                Field::StepIndex => planner.message_id = step_id(fields.next_value()?),
                Field::Model => planner.model = string_value(fields.next_value()?),
                Field::InputTokens => {
                    planner.usage.input_tokens = coerce_count(fields.next_value()?)
                }
                Field::OutputTokens => {
                    planner.usage.output_tokens = coerce_count(fields.next_value()?)
                }
                Field::CacheReadTokens => {
                    planner.usage.cache_read_input_tokens = coerce_count(fields.next_value()?)
                }
                Field::CacheCreationTokens => {
                    planner.usage.cache_creation_input_tokens = coerce_count(fields.next_value()?)
                }
                Field::Other => {
                    fields.next_value::<IgnoredAny>()?;
                }
            }
        }
        if planner.is_antigravity {
            return Ok(AssistantTurn(Some(planner)));
        }
        let claude = message
            .and_then(|raw| serde_json::from_str::<Message>(raw.get()).ok())
            .filter(|message| message.role.as_deref() == Some("assistant"))
            .map(|message| Turn {
                timestamp: claude_timestamp,
                message_id: message.id.filter(|identifier| !identifier.is_empty()),
                model: message.model,
                usage: message.usage,
                is_antigravity: false,
            });
        Ok(AssistantTurn(claude))
    }
}

impl<'de> Deserialize<'de> for AssistantTurn {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_map(TurnVisitor)
    }
}

pub(crate) fn read_turn(line: &str) -> Option<Turn> {
    serde_json::from_str::<AssistantTurn>(line).ok()?.0
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pricing::cost_for;

    #[test]
    fn planner_response_overrides_message_and_maps_lenient_usage() {
        let turn = read_turn(
            r#"{"message":{"role":"user","id":"wrong"},
                "step_index":0, "created_at":"2026-05-10T11:30:00Z","model":"carbon",
                "input_tokens":1000000.9,"output_tokens":true,"cache_read_tokens":1000000,
                "cache_creation_tokens":1000000,"server_tool_use":{"web_search_requests":99},
                "cache_creation":{"ephemeral_1h_input_tokens":1000000},"type":"PLANNER_RESPONSE"}"#,
        )
        .unwrap();
        assert!(turn.is_antigravity);
        assert_eq!(turn.timestamp.as_deref(), Some("2026-05-10T11:30:00Z"));
        assert_eq!(turn.message_id.as_deref(), Some("agy-step:0"));
        assert_eq!(turn.model.as_deref(), Some("carbon"));
        assert!((cost_for(&turn.usage, "carbon") - 18.8).abs() < 1e-9);

        let odd = read_turn(
            r#"{"type":"PLANNER_RESPONSE","created_at":5,"model":7,"input_tokens":"3",
                "cache_read_tokens":-1,"cache_creation_tokens":2.9,"output_tokens":1e400}"#,
        )
        .unwrap();
        assert!(odd.timestamp.is_none() && odd.model.is_none() && odd.message_id.is_none());
        assert_eq!(odd.usage.cache_creation_input_tokens, 2);
        assert_eq!(
            odd.usage.input_tokens + odd.usage.cache_read_input_tokens + odd.usage.output_tokens,
            0
        );
    }

    #[test]
    fn planner_step_identifiers_require_integer_or_string() {
        for (member, expected) in [
            ("", None),
            (r#","step_index":null"#, None),
            (r#","step_index":7"#, Some("agy-step:7")),
            (r#","step_index":"7""#, Some("agy-step:7")),
            (r#","step_index":"""#, Some("agy-step:")),
            (r#","step_index":-3"#, Some("agy-step:-3")),
            (
                r#","step_index":18446744073709551615"#,
                Some("agy-step:18446744073709551615"),
            ),
            (r#","step_index":18446744073709551616"#, None),
            (r#","step_index":7.0"#, None),
            (r#","step_index":7e0"#, None),
            (r#","step_index":true"#, None),
            (r#","step_index":{"a":1}"#, None),
            (r#","step_index":[7]"#, None),
            (r#","step_index":1,"step_index":2"#, Some("agy-step:2")),
            (r#","step_index":1,"step_index":null"#, None),
        ] {
            let line = format!(r#"{{"type":"PLANNER_RESPONSE"{member}}}"#);
            assert_eq!(
                read_turn(&line).unwrap().message_id.as_deref(),
                expected,
                "{line}"
            );
        }
    }

    #[test]
    fn only_assistant_objects_are_turns() {
        for line in [
            r#"{"type":"USER_INPUT","step_index":1}"#,
            r#"{"type":5,"created_at":"x"}"#,
            r#"{"message":{"role":"user"}}"#,
            r#"{"role":"assistant"}"#,
            r#"{"message":"assistant"}"#,
            "[1]",
            "{not json",
        ] {
            assert!(read_turn(line).is_none(), "{line}");
        }
        let turn = read_turn(
            r#"{"timestamp":5,"message":{"role":"assistant","id":"","model":9,"usage":4}}"#,
        )
        .unwrap();
        assert!(!turn.is_antigravity);
        assert!(turn.timestamp.is_none() && turn.model.is_none() && turn.message_id.is_none());
        assert_eq!(cost_for(&turn.usage, ""), 0.0);
    }
}
