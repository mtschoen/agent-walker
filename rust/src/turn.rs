use std::fmt;

use serde::de::{IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer};
use serde_json::Value;

use crate::pricing::{coerce_count, lenient_usage, Usage};

#[derive(Default)]
pub(crate) struct Turn {
    pub timestamp: Option<String>,
    pub message_id: Option<String>,
    pub model: Option<String>,
    pub usage: Usage,
    pub is_antigravity: bool,
}

/// The `message` object of a Claude transcript line, parsed in the same pass
/// as the line itself. Anything that is not a well-formed message (wrong JSON
/// type, repeated known member, wrong tuple arity) yields `None` without
/// failing the line, matching the previous two-pass behavior.
#[derive(Default)]
struct Message {
    role: Option<String>,
    id: Option<String>,
    model: Option<String>,
    usage: Usage,
}

struct MaybeMessage(Option<Message>);

#[derive(Deserialize)]
#[serde(field_identifier, rename_all = "snake_case")]
enum MessageField {
    Role,
    Id,
    Model,
    Usage,
    #[serde(other)]
    Other,
}

struct MessageVisitor;

impl<'de> Visitor<'de> for MessageVisitor {
    type Value = MaybeMessage;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("a message")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut fields: M) -> Result<Self::Value, M::Error> {
        let mut message = Message::default();
        let mut seen = [false; 4];
        let mut valid = true;
        while let Some(field) = fields.next_key()? {
            let slot = match field {
                MessageField::Role => 0,
                MessageField::Id => 1,
                MessageField::Model => 2,
                MessageField::Usage => 3,
                MessageField::Other => {
                    fields.next_value::<IgnoredAny>()?;
                    continue;
                }
            };
            valid &= !seen[slot];
            seen[slot] = true;
            match slot {
                0 => message.role = string_value(fields.next_value()?),
                1 => message.id = string_value(fields.next_value()?),
                2 => message.model = string_value(fields.next_value()?),
                _ => message.usage = lenient_usage(fields.next_value()?),
            }
        }
        Ok(MaybeMessage(valid.then_some(message)))
    }

    /// The tuple form `[role, id, model, usage]`: missing trailing elements
    /// take their defaults, and a fifth element rejects the message.
    fn visit_seq<A: SeqAccess<'de>>(self, mut items: A) -> Result<Self::Value, A::Error> {
        let mut message = Message::default();
        if let Some(role) = items.next_element::<Value>()? {
            message.role = string_value(role);
            if let Some(id) = items.next_element::<Value>()? {
                message.id = string_value(id);
                if let Some(model) = items.next_element::<Value>()? {
                    message.model = string_value(model);
                    if let Some(usage) = items.next_element::<Value>()? {
                        message.usage = lenient_usage(usage);
                        if items.next_element::<IgnoredAny>()?.is_some() {
                            while items.next_element::<IgnoredAny>()?.is_some() {}
                            return Ok(MaybeMessage(None));
                        }
                    }
                }
            }
        }
        Ok(MaybeMessage(Some(message)))
    }

    fn visit_bool<E>(self, _: bool) -> Result<Self::Value, E> {
        Ok(MaybeMessage(None))
    }

    fn visit_i64<E>(self, _: i64) -> Result<Self::Value, E> {
        Ok(MaybeMessage(None))
    }

    fn visit_u64<E>(self, _: u64) -> Result<Self::Value, E> {
        Ok(MaybeMessage(None))
    }

    fn visit_f64<E>(self, _: f64) -> Result<Self::Value, E> {
        Ok(MaybeMessage(None))
    }

    fn visit_str<E>(self, _: &str) -> Result<Self::Value, E> {
        Ok(MaybeMessage(None))
    }

    fn visit_unit<E>(self) -> Result<Self::Value, E> {
        Ok(MaybeMessage(None))
    }
}

impl<'de> Deserialize<'de> for MaybeMessage {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_any(MessageVisitor)
    }
}

fn string_value(value: Value) -> Option<String> {
    match value {
        Value::String(text) => Some(text),
        _ => None,
    }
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
        let mut message: Option<Message> = None;
        let mut planner = Turn::default();

        while let Some(field) = fields.next_key()? {
            match field {
                Field::Type => {
                    planner.is_antigravity =
                        fields.next_value::<Value>()?.as_str() == Some("PLANNER_RESPONSE");
                }
                Field::Timestamp => claude_timestamp = string_value(fields.next_value()?),
                Field::Message => message = fields.next_value::<MaybeMessage>()?.0,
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
    fn malformed_messages_are_skipped_without_failing_the_line() {
        let wrap = |message: &str| {
            read_turn(&format!(
                r#"{{"timestamp":"t","message":{message},"type":"assistant"}}"#
            ))
        };
        let good =
            r#"{"role":"assistant","id":"m","model":"x","usage":{"input_tokens":5},"extra":[1]}"#;
        let turn = wrap(good).unwrap();
        assert_eq!(turn.message_id.as_deref(), Some("m"));
        assert_eq!(turn.usage.input_tokens, 5);
        for bad in [
            "true",
            "-1",
            "1",
            "1.5",
            r#""assistant""#,
            "null",
            "[]",
            r#"["assistant","m","x",{},1]"#,
            r#"["assistant","m","x",{},1,2]"#,
            r#"{"role":"assistant","role":"assistant"}"#,
            r#"{"role":"assistant","usage":{},"usage":{}}"#,
        ] {
            assert!(wrap(bad).is_none(), "{bad}");
        }
        let tuple = wrap(r#"["assistant","m",7,{"input_tokens":3}]"#).unwrap();
        assert_eq!(tuple.message_id.as_deref(), Some("m"));
        assert!(tuple.model.is_none());
        assert_eq!(tuple.usage.input_tokens, 3);
        let lenient = wrap(r#"{"role":"assistant","usage":5,"id":"","model":{}}"#).unwrap();
        assert!(lenient.message_id.is_none() && lenient.model.is_none());
        assert_eq!(lenient.usage.input_tokens, 0);
    }

    #[test]
    fn short_tuple_messages_default_the_missing_elements() {
        let wrap = |message: &str| {
            read_turn(&format!(r#"{{"timestamp":"t","message":{message}}}"#)).unwrap()
        };
        let role_only = wrap(r#"["assistant"]"#);
        assert!(role_only.message_id.is_none() && role_only.model.is_none());
        let two = wrap(r#"["assistant","m"]"#);
        assert_eq!(two.message_id.as_deref(), Some("m"));
        assert!(two.model.is_none());
        let three = wrap(r#"["assistant","m","x"]"#);
        assert_eq!(three.model.as_deref(), Some("x"));
        assert_eq!(three.usage.input_tokens, 0);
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
