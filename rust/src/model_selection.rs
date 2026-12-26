//! SPEC.md "Antigravity model selection": a planner turn that names no model
//! takes the latest selection earlier in the same transcript.

use serde_json::{Map, Value};

use crate::turn::{read_turn, Turn};

/// Byte prefilter; free of characters a JSON writer may escape.
const MARKER: &str = "USER_SETTINGS_CHANGE";
const TAG: &str = "<USER_SETTINGS_CHANGE>";
const NOTICE: &str = "The user changed setting `Model Selection` from ";
const ASCII_WHITESPACE: [char; 6] = [' ', '\t', '\n', '\r', '\x0b', '\x0c'];

/// Reads the lines of one transcript file, in order.
#[derive(Default)]
pub(crate) struct TurnReader {
    selected: String,
}

impl TurnReader {
    pub(crate) fn read(&mut self, line: &str) -> Option<Turn> {
        if let Some(model) = selected_model(line) {
            self.selected = model;
            return None;
        }
        let mut turn = read_turn(line)?;
        if turn.is_antigravity
            && !self.selected.is_empty()
            && turn.model.as_deref().is_none_or(str::is_empty)
        {
            turn.model = Some(self.selected.clone());
        }
        Some(turn)
    }
}

/// The model id a settings-change line selects: "Gemini 4 Neon (High)" is
/// "gemini-4-neon-high".
fn selected_model(line: &str) -> Option<String> {
    if !line.contains(MARKER) {
        return None;
    }
    let entry: Map<String, Value> = serde_json::from_str(line).ok()?;
    if entry.get("type")?.as_str()? != "USER_INPUT" {
        return None;
    }
    let content = entry.get("content")?.as_str()?;
    if !content.contains(TAG) {
        return None;
    }
    let (_, change) = content.split_once(NOTICE)?;
    let (_, target) = change.split_once(" to ")?;
    let target = target.split('\n').next()?.split(". ").next()?;
    let target = target.trim_matches(ASCII_WHITESPACE);
    let target = target.strip_suffix('.').unwrap_or(target);
    if target == "None" {
        return None;
    }
    let words: Vec<&str> = target
        .split(|character| ASCII_WHITESPACE.contains(&character) || "()".contains(character))
        .filter(|word| !word.is_empty())
        .collect();
    (!words.is_empty()).then(|| words.join("-").to_ascii_lowercase())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn line(entry_type: &str, content: &str) -> String {
        serde_json::json!({"type": entry_type, "content": content}).to_string()
    }

    fn change(target: &str) -> String {
        format!("{TAG}\n{NOTICE}None to {target}")
    }

    #[test]
    fn display_names_become_model_ids() {
        for (target, expected) in [
            (
                "Gemini 4 Hydrogen (Medium). More.",
                Some("gemini-4-hydrogen-medium"),
            ),
            ("Gemini 3.5 Flash (High).", Some("gemini-3.5-flash-high")),
            ("Orchestrator (Neon)\nMore.", Some("orchestrator-neon")),
            ("Claude Opus 5.5", Some("claude-opus-5.5")),
            ("None.", None),
            ("()", None),
            ("", None),
        ] {
            let selected = selected_model(&line("USER_INPUT", &change(target)));
            assert_eq!(selected.as_deref(), expected, "{target}");
        }
    }

    #[test]
    fn other_lines_select_nothing() {
        let good = change("Gemini 4 Neon (High)");
        for other in [
            line("PLANNER_RESPONSE", &good),
            line("USER_INPUT", &good.replace("<USER_", "<OTHER_")),
            line("USER_INPUT", &format!("{TAG} nothing changed")),
            line("USER_INPUT", &format!("{TAG}{NOTICE}nothing")),
            format!(r#"["{MARKER}"]"#),
            format!(r#"{{"note":"{MARKER}"}}"#),
            format!(r#"{{"type":7,"note":"{MARKER}"}}"#),
            format!(r#"{{"type":"USER_INPUT","note":"{MARKER}"}}"#),
            format!(r#"{{"type":"USER_INPUT","content":7,"note":"{MARKER}"}}"#),
        ] {
            assert_eq!(selected_model(&other), None, "{other}");
        }
    }

    #[test]
    fn selection_fills_only_a_missing_planner_model() {
        let mut reader = TurnReader::default();
        let planner = |model: &str| format!(r#"{{"type":"PLANNER_RESPONSE","model":"{model}"}}"#);
        let unnamed = reader.read(&planner("")).unwrap();
        assert_eq!(unnamed.model.as_deref(), Some(""));
        assert!(reader.read(&line("USER_INPUT", &change("Neon"))).is_none());
        for (model, expected) in [("", "neon"), ("carbon", "carbon")] {
            let turn = reader.read(&planner(model)).unwrap();
            assert_eq!(turn.model.as_deref(), Some(expected));
        }
    }
}
