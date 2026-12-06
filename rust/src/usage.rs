//! Streaming parsing of a transcript `usage` object, read straight off the
//! deserializer instead of through an intermediate `serde_json::Value`.
//!
//! SPEC.md "Lenient per-field parsing": wrong-typed leaves count as 0, a
//! non-object subtree is absent, unknown members are skipped, a repeated
//! member keeps its last value, and a token count is `trunc(n)` when it fits
//! in `u64` and 0 otherwise (so `1e400` is 0, never a failed line).
//!
//! A token count is read as a borrowed `RawValue` and converted from its
//! source text, so no count is ever evaluated by serde_json. Objects are
//! read with `deserialize_any`; under the `arbitrary_precision` feature a
//! number in an object position arrives as a map whose single member name is
//! not one of ours, so it is skipped and the object stays at its default.

use std::fmt;
use std::marker::PhantomData;

use serde::de::{IgnoredAny, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer};
use serde_json::value::RawValue;

#[derive(Default)]
pub struct Usage {
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub cache_read_input_tokens: u64,
    pub cache_creation_input_tokens: u64,
    pub(crate) cache_creation: CacheCreation,
    pub(crate) server_tool_use: ServerToolUse,
}

#[derive(Default)]
pub(crate) struct CacheCreation {
    pub ephemeral_5m_input_tokens: u64,
    pub ephemeral_1h_input_tokens: u64,
}

#[derive(Default)]
pub(crate) struct ServerToolUse {
    pub web_search_requests: u64,
}

#[derive(Deserialize)]
#[serde(field_identifier, rename_all = "snake_case")]
enum UsageField {
    InputTokens,
    OutputTokens,
    CacheReadInputTokens,
    CacheCreationInputTokens,
    CacheCreation,
    ServerToolUse,
    #[serde(other)]
    Other,
}

#[derive(Deserialize)]
#[serde(field_identifier)]
enum CacheCreationField {
    #[serde(rename = "ephemeral_5m_input_tokens")]
    FiveMinute,
    #[serde(rename = "ephemeral_1h_input_tokens")]
    OneHour,
    #[serde(other)]
    Other,
}

#[derive(Deserialize)]
#[serde(field_identifier, rename_all = "snake_case")]
enum ServerToolUseField {
    WebSearchRequests,
    #[serde(other)]
    Other,
}

/// A JSON object read member by member; any other JSON value is the default.
trait Members: Default {
    /// Reads one member; `false` once the object has no more members.
    fn read_member<'de, A: MapAccess<'de>>(&mut self, map: &mut A) -> Result<bool, A::Error>;
}

impl Members for Usage {
    fn read_member<'de, A: MapAccess<'de>>(&mut self, map: &mut A) -> Result<bool, A::Error> {
        let Some(field) = map.next_key::<UsageField>()? else {
            return Ok(false);
        };
        match field {
            UsageField::InputTokens => self.input_tokens = map.next_value::<Count>()?.0,
            UsageField::OutputTokens => self.output_tokens = map.next_value::<Count>()?.0,
            UsageField::CacheReadInputTokens => {
                self.cache_read_input_tokens = map.next_value::<Count>()?.0
            }
            UsageField::CacheCreationInputTokens => {
                self.cache_creation_input_tokens = map.next_value::<Count>()?.0
            }
            UsageField::CacheCreation => {
                self.cache_creation = map.next_value::<Lenient<CacheCreation>>()?.0
            }
            UsageField::ServerToolUse => {
                self.server_tool_use = map.next_value::<Lenient<ServerToolUse>>()?.0
            }
            UsageField::Other => {
                map.next_value::<IgnoredAny>()?;
            }
        }
        Ok(true)
    }
}

impl Members for CacheCreation {
    fn read_member<'de, A: MapAccess<'de>>(&mut self, map: &mut A) -> Result<bool, A::Error> {
        let Some(field) = map.next_key::<CacheCreationField>()? else {
            return Ok(false);
        };
        match field {
            CacheCreationField::FiveMinute => {
                self.ephemeral_5m_input_tokens = map.next_value::<Count>()?.0
            }
            CacheCreationField::OneHour => {
                self.ephemeral_1h_input_tokens = map.next_value::<Count>()?.0
            }
            CacheCreationField::Other => {
                map.next_value::<IgnoredAny>()?;
            }
        }
        Ok(true)
    }
}

impl Members for ServerToolUse {
    fn read_member<'de, A: MapAccess<'de>>(&mut self, map: &mut A) -> Result<bool, A::Error> {
        let Some(field) = map.next_key::<ServerToolUseField>()? else {
            return Ok(false);
        };
        match field {
            ServerToolUseField::WebSearchRequests => {
                self.web_search_requests = map.next_value::<Count>()?.0
            }
            ServerToolUseField::Other => {
                map.next_value::<IgnoredAny>()?;
            }
        }
        Ok(true)
    }
}

struct Lenient<T>(T);

struct MembersVisitor<T>(PhantomData<T>);

impl<'de, T: Members> Visitor<'de> for MembersVisitor<T> {
    type Value = Lenient<T>;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("any JSON value")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Self::Value, M::Error> {
        let mut members = T::default();
        while members.read_member(&mut map)? {}
        Ok(Lenient(members))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut items: A) -> Result<Self::Value, A::Error> {
        while items.next_element::<IgnoredAny>()?.is_some() {}
        Ok(Lenient(T::default()))
    }

    fn visit_bool<E>(self, _: bool) -> Result<Self::Value, E> {
        Ok(Lenient(T::default()))
    }

    // Integers that fit 64 bits arrive here; every other number arrives as a
    // map under `arbitrary_precision` and is handled by `visit_map`.
    fn visit_i64<E>(self, _: i64) -> Result<Self::Value, E> {
        Ok(Lenient(T::default()))
    }

    fn visit_u64<E>(self, _: u64) -> Result<Self::Value, E> {
        Ok(Lenient(T::default()))
    }

    fn visit_str<E>(self, _: &str) -> Result<Self::Value, E> {
        Ok(Lenient(T::default()))
    }

    fn visit_unit<E>(self) -> Result<Self::Value, E> {
        Ok(Lenient(T::default()))
    }
}

impl<'de, T: Members> Deserialize<'de> for Lenient<T> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_any(MembersVisitor(PhantomData))
    }
}

impl<'de> Deserialize<'de> for Usage {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        Lenient::<Usage>::deserialize(deserializer).map(|lenient| lenient.0)
    }
}

/// A token count: a JSON number in [0, 2^64) truncated toward zero, else 0.
/// Needs borrowed input (`from_str` / `from_slice`): from a reader every count reads 0.
pub(crate) struct Count(pub u64);

/// Converts the source text of one JSON value. Strings, literals, arrays and
/// objects never parse as a number, so they count as 0.
fn count_from_text(text: &str) -> u64 {
    text.parse::<u64>().unwrap_or_else(|_| {
        text.parse::<f64>()
            .ok()
            .filter(|number| (0.0..18_446_744_073_709_551_616.0).contains(number))
            .map_or(0, |number| number as u64)
    })
}

impl<'de> Deserialize<'de> for Count {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        <&RawValue>::deserialize(deserializer).map(|raw| Count(count_from_text(raw.get())))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde::de::{Error, Unexpected};

    #[test]
    fn counts_convert_source_text() {
        for (text, expected) in [
            ("7", 7),
            ("1.9", 1),
            ("2e2", 200),
            ("-0", 0),
            ("-5", 0),
            ("1e400", 0),
            ("18446744073709551615", u64::MAX),
            ("18446744073709551616", 0),
            ("\"8\"", 0),
            ("true", 0),
            ("null", 0),
            ("{\"a\":1}", 0),
            ("[1]", 0),
        ] {
            assert_eq!(count_from_text(text), expected, "{text}");
        }
    }

    #[test]
    fn numbers_in_object_positions_leave_the_default() {
        for usage in [
            "1e400", "-1", "7", "2.5", "\"x\"", "null", "true", "[1e400]",
        ] {
            let parsed: Usage = serde_json::from_str(usage).unwrap();
            assert_eq!(parsed.input_tokens, 0, "{usage}");
        }
        let usage: Usage = serde_json::from_str(
            r#"{"input_tokens":1,"input_tokens":4,"cache_creation":1e400,
                "server_tool_use":{"web_search_requests":3,"other":1e400}}"#,
        )
        .unwrap();
        assert_eq!(usage.input_tokens, 4);
        assert_eq!(usage.server_tool_use.web_search_requests, 3);
    }

    #[test]
    fn visitor_describes_what_it_expects() {
        let error = serde_json::Error::invalid_type(
            Unexpected::Unit,
            &MembersVisitor::<Usage>(PhantomData),
        );
        assert!(error.to_string().contains("any JSON value"));
    }
}
