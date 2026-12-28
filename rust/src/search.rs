// Search subcommand: substring/regex match across transcript content.
// See ../SPEC.md (post-merge) or
// skills-dev/docs/superpowers/specs/claude-walker-search.md (pre-merge)
// for the CLI contract.

use rayon::prelude::*;
use regex::Regex;
use serde::de::{Deserializer, MapAccess, Visitor};
use serde::Deserialize;
use serde_json::value::RawValue;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::fs::{read_dir, DirEntry};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::time::{Instant, UNIX_EPOCH};

use crate::content::{
    extract_codex_event, extract_codex_response_item, extract_queue_op_text, extract_text,
    is_only_tool_blocks,
};
use crate::walker_roots::{TranscriptFormat, TranscriptRoot};
use crate::{current_unix, parse_iso8601, walker_roots};

#[derive(Clone, Copy, Debug, PartialEq)]
enum Role {
    User,
    Assistant,
    Both,
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Format {
    Pretty,
    Jsonl,
}

struct SearchArgs {
    pattern: String,
    regex: bool,
    case_sensitive: bool,
    role: Role,
    since: Option<f64>,
    until: Option<f64>,
    cwd: Option<CwdFilter>,
    context: u32,
    limit: u32,
    count_only: bool,
    include_tool_blocks: bool,
    include_queue_ops: bool,
    format: Format,
    snippet_chars: u32,
    transcript_format: Option<TranscriptFormat>,
    projects_root: Option<PathBuf>,
    extra_projects_roots: Vec<PathBuf>,
    archive_roots: Vec<PathBuf>,
    read_config: bool,
}

fn parse_args(raw: &[String]) -> Result<SearchArgs, String> {
    let mut pattern: Option<String> = None;
    let mut regex = false;
    let mut case_sensitive = false;
    let mut role = Role::Both;
    let mut since_raw: Option<String> = None;
    let mut until_raw: Option<String> = None;
    let mut cwd: Option<String> = None;
    let mut any_cwd_explicit = false;
    let mut context: u32 = 1;
    let mut limit: u32 = 50;
    let mut count_only = false;
    let mut include_tool_blocks = false;
    let mut include_queue_ops = false;
    let mut format = Format::Pretty;
    let mut snippet_chars: u32 = 240;
    let mut transcript_format: Option<TranscriptFormat> = None;
    let mut projects_root: Option<PathBuf> = None;
    let mut extra_projects_roots: Vec<PathBuf> = Vec::new();
    let mut archive_roots: Vec<PathBuf> = Vec::new();
    let mut read_config = true;
    let mut now_override: Option<f64> = None;

    let mut iter = raw.iter();
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--regex" => regex = true,
            "--case-sensitive" => case_sensitive = true,
            "--role" => {
                let v = iter.next().ok_or("--role needs a value")?;
                role = match v.as_str() {
                    "user" => Role::User,
                    "assistant" => Role::Assistant,
                    "both" => Role::Both,
                    other => {
                        return Err(format!(
                            "--role: invalid value {other}; expected user|assistant|both"
                        ))
                    }
                };
            }
            "--since" => since_raw = Some(iter.next().ok_or("--since needs a value")?.clone()),
            "--until" => until_raw = Some(iter.next().ok_or("--until needs a value")?.clone()),
            "--cwd" => cwd = Some(iter.next().ok_or("--cwd needs a value")?.clone()),
            "--any-cwd" => any_cwd_explicit = true,
            "--context" => {
                context = iter
                    .next()
                    .ok_or("--context needs a value")?
                    .parse()
                    .map_err(|e| format!("--context: {e}"))?;
            }
            "--limit" => {
                limit = iter
                    .next()
                    .ok_or("--limit needs a value")?
                    .parse()
                    .map_err(|e| format!("--limit: {e}"))?;
            }
            "--count-only" => count_only = true,
            "--include-tool-blocks" => include_tool_blocks = true,
            "--include-queue-ops" => include_queue_ops = true,
            "--format" => {
                let v = iter.next().ok_or("--format needs a value")?;
                format = match v.as_str() {
                    "pretty" => Format::Pretty,
                    "jsonl" => Format::Jsonl,
                    other => {
                        return Err(format!(
                            "--format: invalid value {other}; expected pretty|jsonl"
                        ))
                    }
                };
            }
            "--snippet-chars" => {
                snippet_chars = iter
                    .next()
                    .ok_or("--snippet-chars needs a value")?
                    .parse()
                    .map_err(|e| format!("--snippet-chars: {e}"))?;
            }
            "--transcript-format" => {
                let value = iter.next().ok_or("--transcript-format needs a value")?;
                transcript_format = match value.as_str() {
                    "claude-code" => Some(TranscriptFormat::ClaudeCode),
                    "codex" => Some(TranscriptFormat::Codex),
                    "qwen-code" => Some(TranscriptFormat::QwenCode),
                    "kimi-code" => Some(TranscriptFormat::KimiCode),
                    other => {
                        return Err(format!(
                        "--transcript-format: invalid value {other}; expected claude-code|codex|qwen-code|kimi-code"
                    ))
                    }
                };
            }
            "--projects-root" => {
                projects_root = Some(PathBuf::from(
                    iter.next().ok_or("--projects-root needs a value")?,
                ));
            }
            "--extra-projects-root" => {
                extra_projects_roots.push(PathBuf::from(
                    iter.next().ok_or("--extra-projects-root needs a value")?,
                ));
            }
            "--archive-root" => {
                archive_roots.push(PathBuf::from(
                    iter.next().ok_or("--archive-root needs a value")?,
                ));
            }
            "--no-config" => {
                read_config = false;
            }
            "--now" => {
                now_override = Some(
                    iter.next()
                        .ok_or("--now needs a value")?
                        .parse()
                        .map_err(|e| format!("--now: {e}"))?,
                );
            }
            s if s.starts_with("--") => return Err(format!("unknown flag: {s}")),
            _ => {
                if pattern.is_some() {
                    return Err(format!("unexpected positional argument: {arg}"));
                }
                pattern = Some(arg.clone());
            }
        }
    }

    let pattern = pattern.ok_or("pattern must be non-empty")?;
    if pattern.is_empty() {
        return Err("pattern must be non-empty".into());
    }
    if cwd.is_some() && any_cwd_explicit {
        return Err("--cwd and --any-cwd are mutually exclusive".into());
    }
    let cwd = cwd
        .map(|value| {
            let invoking = std::env::current_dir()
                .ok()
                .map(|directory| directory.to_string_lossy().into_owned());
            CwdFilter::parse(&value, invoking.as_deref()).map_err(|e| format!("--cwd: {e}"))
        })
        .transpose()?;

    let now = now_override.unwrap_or_else(current_unix);
    let since = match since_raw {
        Some(s) => {
            Some(parse_time_arg(&s, now).map_err(|e| format!("bad time: --since={s} ({e})"))?)
        }
        None => None,
    };
    let until = match until_raw {
        Some(s) => {
            Some(parse_time_arg(&s, now).map_err(|e| format!("bad time: --until={s} ({e})"))?)
        }
        None => None,
    };

    Ok(SearchArgs {
        pattern,
        regex,
        case_sensitive,
        role,
        since,
        until,
        cwd,
        context,
        limit,
        count_only,
        include_tool_blocks,
        include_queue_ops,
        format,
        snippet_chars,
        transcript_format,
        projects_root,
        extra_projects_roots,
        archive_roots,
        read_config,
    })
}

fn parse_time_arg(s: &str, now: f64) -> Result<f64, String> {
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return Err("empty value".into());
    }
    // trimmed is non-empty (guarded above), so last() always yields a char.
    let last = trimmed.chars().next_back().expect("non-empty after guard");
    let multiplier = match last {
        'd' => Some(86_400.0_f64),
        'h' => Some(3_600.0),
        'm' => Some(60.0),
        's' => Some(1.0),
        _ => None,
    };
    if let Some(multiplier) = multiplier {
        let head = &trimmed[..trimmed.len() - last.len_utf8()];
        if !head.is_empty() && head.chars().all(|c| c.is_ascii_digit() || c == '.') {
            let n: f64 = head.parse().map_err(|e| format!("relative prefix: {e}"))?;
            return Ok(now - n * multiplier);
        }
    }
    parse_iso8601(trimmed).ok_or_else(|| format!("not RFC3339 or relative: {trimmed}"))
}

/// A lexically normalized absolute directory in its own path syntax.
#[derive(Clone, Debug, PartialEq)]
struct Location {
    windows: bool,
    root: String,
    components: Vec<String>,
}

impl Location {
    fn key(&self) -> String {
        let separator = if self.windows { "\\" } else { "/" };
        format!(
            "{}|{}{}{}",
            if self.windows { 'w' } else { 'p' },
            self.root,
            separator,
            self.components.join(separator)
        )
    }
}

/// Windows paths fold case with this fixed rule set on every host (SPEC.md
/// "--cwd paths"): ASCII, Latin-1, Latin Extended-A, basic Greek and Cyrillic
/// simple lowercase pairs. Every implementation shares it so they agree.
fn fold_code_point(character: char) -> char {
    let code = character as u32;
    let folded = match code {
        0x41..=0x5A | 0xC0..=0xD6 | 0xD8..=0xDE => code + 0x20,
        0x100..=0x12F | 0x132..=0x137 | 0x14A..=0x177 => code | 1,
        0x139..=0x148 | 0x179..=0x17E if code % 2 == 1 => code + 1,
        0x178 => 0xFF,
        0x391..=0x3A1 | 0x3A3..=0x3A9 => code + 0x20,
        0x400..=0x40F => code + 0x50,
        0x410..=0x42F => code + 0x20,
        _ => code,
    };
    char::from_u32(folded).unwrap_or(character)
}

fn fold_windows(text: &str) -> String {
    text.chars().map(fold_code_point).collect()
}

fn split_components(text: &str, windows: bool) -> Vec<String> {
    text.split(|character: char| character == '/' || (windows && character == '\\'))
        .map(str::to_string)
        .collect()
}

/// Drops empty and `.` components and applies `..` without climbing above the root.
fn make_location(windows: bool, root: &str, components: &[String]) -> Location {
    let mut kept: Vec<String> = Vec::new();
    for component in components {
        match component.as_str() {
            "" | "." => {}
            ".." => {
                kept.pop();
            }
            _ if windows => kept.push(fold_windows(component)),
            _ => kept.push(component.clone()),
        }
    }
    Location {
        windows,
        root: if windows {
            fold_windows(root)
        } else {
            root.to_string()
        },
        components: kept,
    }
}

fn unc_location(text: &str) -> Option<Location> {
    let rest = &text[2..];
    if rest.starts_with(['/', '\\']) {
        return None;
    }
    let components: Vec<String> = split_components(rest, true)
        .into_iter()
        .filter(|part| !part.is_empty())
        .collect();
    if components.len() < 2 {
        return None;
    }
    let root = format!("\\\\{}\\{}", components[0], components[1]);
    Some(make_location(true, &root, &components[2..]))
}

/// Every reading of an absolute path, or `None` for a relative path. The first
/// location is the literal reading; later ones are aliases: the Git Bash drive
/// spelling (`/c/...`) and the UNC reading of a leading `//`.
fn absolute_locations(text: &str) -> Result<Option<Vec<Location>>, String> {
    let bytes = text.as_bytes();
    if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        if bytes.len() == 2 || !matches!(bytes[2], b'/' | b'\\') {
            return Err(format!(
                "{text:?} names a drive without a directory; give the full path"
            ));
        }
        return Ok(Some(vec![make_location(
            true,
            &text[..2],
            &split_components(&text[3..], true),
        )]));
    }
    let mut readings: Vec<Location> = Vec::new();
    if text.starts_with('/') {
        let literal = make_location(false, "", &split_components(text, false));
        if let Some(first) = literal.components.first() {
            if first.len() == 1 && first.as_bytes()[0].is_ascii_alphabetic() {
                let drive = format!("{first}:");
                let alias = make_location(true, &drive, &literal.components[1..]);
                readings.push(literal.clone());
                readings.push(alias);
            }
        }
        if readings.is_empty() {
            readings.push(literal);
        }
    }
    if text.starts_with("//") || text.starts_with("\\\\") {
        readings.extend(unc_location(text));
    }
    if !readings.is_empty() {
        return Ok(Some(readings));
    }
    if text.starts_with('\\') {
        return Err(format!(
            "{text:?} starts with a backslash but names no drive or UNC share"
        ));
    }
    Ok(None)
}

/// The directories a `--cwd` value names, as normalized comparison keys.
struct CwdFilter {
    spelling: String,
    keys: Vec<String>,
}

impl CwdFilter {
    /// Relative values resolve against `invoking_directory` in that directory's
    /// own path syntax. Fails when the value cannot be read as a path.
    fn parse(value: &str, invoking_directory: Option<&str>) -> Result<CwdFilter, String> {
        if value.trim().is_empty() {
            return Err("value must not be empty".into());
        }
        if value.contains('\0') {
            return Err("value must not contain a NUL character".into());
        }
        let keys = match absolute_locations(value)? {
            Some(readings) => readings.iter().map(Location::key).collect(),
            None => {
                let base = invoking_directory
                    .filter(|directory| !directory.is_empty())
                    .map(absolute_locations)
                    .transpose()?
                    .flatten()
                    .and_then(|readings| readings.into_iter().next())
                    .ok_or_else(|| {
                        format!(
                            "{value:?} is relative and the working directory is not an absolute path"
                        )
                    })?;
                let mut joined = base.components.clone();
                joined.extend(split_components(value, base.windows));
                vec![make_location(base.windows, &base.root, &joined).key()]
            }
        };
        Ok(CwdFilter {
            spelling: value.to_string(),
            keys,
        })
    }

    /// True when a recorded directory, read literally, is one of the filter's
    /// directories. A recorded path that is not absolute never matches.
    fn matches(&self, recorded: &str) -> bool {
        if recorded.trim().is_empty() {
            return false;
        }
        match absolute_locations(recorded) {
            Ok(Some(readings)) => self.keys.contains(&readings[0].key()),
            _ => false,
        }
    }
}

/// serde_json's `arbitrary_precision` and `raw_value` features, enabled
/// crate-wide for the turn reader, make `Value` read an object whose first key
/// starts with this marker as a number or as embedded JSON text. Lines that
/// contain it take `parse_plain`, which reads every object as a plain object.
const SERDE_PRIVATE_MARKER: &[u8] = b"$serde_json::private::";

struct PlainObject(Vec<(String, Box<RawValue>)>);

impl<'de> Deserialize<'de> for PlainObject {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Members;
        impl<'de> Visitor<'de> for Members {
            type Value = PlainObject;
            fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
                formatter.write_str("a JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<PlainObject, A::Error> {
                let mut members = Vec::new();
                while let Some(member) = map.next_entry()? {
                    members.push(member);
                }
                Ok(PlainObject(members))
            }
        }
        deserializer.deserialize_map(Members)
    }
}

/// The deepest container nesting `serde_json::from_str::<Value>` accepts
/// (127 levels: its recursion limit of 128 rejects the 128th). RawValue
/// capture does not enforce that limit, so `parse_plain` counts levels
/// itself: it accepts and rejects exactly the lines the normal parser does,
/// and its recursion stays bounded.
const MAXIMUM_PLAIN_DEPTH: usize = 127;

/// `serde_json::from_str::<Value>` without the private-key readings: object
/// keys are plain strings, so only scalars reach `Value`'s own parser.
fn parse_plain(text: &str) -> serde_json::Result<Value> {
    parse_plain_within(text, MAXIMUM_PLAIN_DEPTH)
}

fn parse_plain_within(text: &str, remaining_depth: usize) -> serde_json::Result<Value> {
    let opener = text.trim_start().as_bytes().first().copied();
    if matches!(opener, Some(b'{' | b'[')) && remaining_depth == 0 {
        return Err(serde::de::Error::custom("recursion limit exceeded"));
    }
    match opener {
        Some(b'{') => {
            let mut object = serde_json::Map::new();
            for (key, value) in serde_json::from_str::<PlainObject>(text)?.0 {
                object.insert(key, parse_plain_within(value.get(), remaining_depth - 1)?);
            }
            Ok(Value::Object(object))
        }
        Some(b'[') => serde_json::from_str::<Vec<Box<RawValue>>>(text)?
            .iter()
            .map(|item| parse_plain_within(item.get(), remaining_depth - 1))
            .collect::<serde_json::Result<_>>()
            .map(Value::Array),
        _ => serde_json::from_str(text),
    }
}

#[derive(Debug)]
struct ScanMessage {
    line_number: u32,
    timestamp: Option<f64>,
    timestamp_str: String,
    role: String,
    text_default: String,
    text_with_tools: String,
    is_only_tool_blocks: bool,
}

fn scan_file(
    path: &Path,
    transcript_format: TranscriptFormat,
    include_queue_ops: bool,
    include_tool_blocks: bool,
    prefilter: Option<&PreFilter>,
) -> Vec<ScanMessage> {
    let mut out: Vec<ScanMessage> = Vec::new();
    let data = match crate::archive::read_transcript(path) {
        Some(data) => data,
        None => return out,
    };
    // File-level literal pre-filter: runs on the inflated plaintext bytes, so
    // a compressed .jsonl.zst is searched after decompression just like .jsonl.
    // A transcript whose raw bytes can neither contain nor decode to the literal
    // cannot produce a hit; skip all JSON parsing (see PreFilter).
    // Context turns are only emitted for files WITH hits, so whole-file
    // skipping cannot change any output.
    if let Some(pf) = prefilter {
        if !pf.contains(&data) {
            return out;
        }
    }
    // One scan per file keeps the marker check off the per-line path.
    let marked = memchr::memmem::find(&data, SERDE_PRIVATE_MARKER).is_some();
    for (idx, raw) in data.split(|&b| b == b'\n').enumerate() {
        // Mirrors the previous BufReader::lines() semantics: invalid-UTF-8
        // lines are skipped, surrounding lines keep their numbering.
        let line = match std::str::from_utf8(raw) {
            Ok(s) => s.trim(),
            Err(_) => continue,
        };
        if line.is_empty() {
            continue;
        }
        let parsed = if marked && memchr::memmem::find(raw, SERDE_PRIVATE_MARKER).is_some() {
            parse_plain(line)
        } else {
            // A marker key spelled with escapes misses the byte check; a line
            // it broke is retried plain. Only failing lines pay for the retry.
            serde_json::from_str(line).or_else(|_| parse_plain(line))
        };
        let entry: Value = match parsed {
            Ok(e) => e,
            Err(_) => continue,
        };
        if transcript_format == TranscriptFormat::KimiCode {
            let Some((role, text)) = crate::content::extract_kimi(&entry) else {
                continue;
            };
            let (timestamp, timestamp_str) = parse_kimi_event_time(entry.get("time"));
            out.push(ScanMessage {
                line_number: (idx + 1) as u32,
                timestamp,
                timestamp_str,
                role: role.to_string(),
                text_default: text.clone(),
                text_with_tools: text,
                is_only_tool_blocks: false,
            });
            continue;
        }
        if transcript_format == TranscriptFormat::QwenCode {
            let Some((role, text)) = crate::content::extract_qwen(&entry) else {
                continue;
            };
            let timestamp_str = entry
                .get("timestamp")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            out.push(ScanMessage {
                line_number: (idx + 1) as u32,
                timestamp: parse_iso8601(&timestamp_str),
                timestamp_str,
                role: role.to_string(),
                text_default: text.clone(),
                text_with_tools: text,
                is_only_tool_blocks: false,
            });
            continue;
        }
        if transcript_format == TranscriptFormat::Codex {
            let Some(payload) = entry.get("payload") else {
                continue;
            };
            let message = match entry.get("type").and_then(Value::as_str) {
                Some("event_msg") => extract_codex_event(payload),
                Some("response_item") => extract_codex_response_item(payload),
                _ => None,
            };
            let Some((role, text)) = message else {
                continue;
            };
            let timestamp_str = entry
                .get("timestamp")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let timestamp = parse_iso8601(&timestamp_str);
            out.push(ScanMessage {
                line_number: (idx + 1) as u32,
                timestamp,
                timestamp_str,
                role: role.to_string(),
                text_default: text.clone(),
                text_with_tools: text,
                is_only_tool_blocks: false,
            });
            continue;
        }
        // Queue-operation entries have no `message` object: the text lives in a
        // root-level `content` string. Only indexed when --include-queue-ops is
        // set; content-bearing enqueue/popAll surface, empty remove/dequeue are
        // dropped by extract_queue_op_text. They count as role:user.
        if entry.get("type").and_then(|v| v.as_str()) == Some("queue-operation") {
            if !include_queue_ops {
                continue;
            }
            let text = match extract_queue_op_text(&entry) {
                Some(t) => t,
                None => continue,
            };
            let timestamp_str = entry
                .get("timestamp")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let timestamp = if timestamp_str.is_empty() {
                None
            } else {
                parse_iso8601(&timestamp_str)
            };
            out.push(ScanMessage {
                line_number: (idx + 1) as u32,
                timestamp,
                timestamp_str,
                role: "user".to_string(),
                text_default: text.clone(),
                text_with_tools: text,
                is_only_tool_blocks: false,
            });
            continue;
        }
        let message = match entry.get("message") {
            Some(m) => m,
            None => continue,
        };
        let role = message
            .get("role")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        if role.is_empty() {
            continue;
        }
        let content = match message.get("content") {
            Some(c) => c,
            None => continue,
        };
        let timestamp_str = entry
            .get("timestamp")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let timestamp = if timestamp_str.is_empty() {
            None
        } else {
            parse_iso8601(&timestamp_str)
        };
        let text_default = extract_text(content, false);
        // The with-tools variant costs a second content walk + allocation;
        // only build it when --include-tool-blocks will actually read it.
        let text_with_tools = if include_tool_blocks {
            extract_text(content, true)
        } else {
            String::new()
        };
        let only_tool_blocks = is_only_tool_blocks(content);
        out.push(ScanMessage {
            line_number: (idx + 1) as u32,
            timestamp,
            timestamp_str,
            role,
            text_default,
            text_with_tools,
            is_only_tool_blocks: only_tool_blocks,
        });
    }
    out
}

struct DiscoveredFile {
    path: PathBuf,
    slug: String,
    session_id: String,
    host_root: String,
    format: TranscriptFormat,
    session_title: Option<String>,
    session_created_at: Option<String>,
    session_updated_at: Option<String>,
}

const MAX_EPOCH_MS: i64 = 253_402_300_799_999;

fn format_epoch_ms_rfc3339(ms: i64) -> String {
    let total_secs = ms / 1000;
    let millis = ms % 1000;
    let days = total_secs / 86_400;
    let rem = total_secs % 86_400;
    let hour = rem / 3600;
    let minute = (rem % 3600) / 60;
    let second = rem % 60;
    // Howard Hinnant's civil-from-days algorithm (UTC, 1970..=9999).
    let z = days + 719_468;
    let era = z / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    if month <= 2 {
        year += 1;
    }
    format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{millis:03}Z")
}

fn json_number_to_epoch_ms(value: &Value) -> Option<i64> {
    if let Some(i) = value.as_i64() {
        return (0..=MAX_EPOCH_MS).contains(&i).then_some(i);
    }
    let f = value.as_f64()?;
    if !f.is_finite() || f < 0.0 || f > MAX_EPOCH_MS as f64 {
        return None;
    }
    Some(f.round() as i64)
}

fn parse_kimi_event_time(value: Option<&Value>) -> (Option<f64>, String) {
    let Some(ms) = value.and_then(json_number_to_epoch_ms) else {
        return (None, String::new());
    };
    (Some(ms as f64 / 1000.0), format_epoch_ms_rfc3339(ms))
}

fn parse_kimi_state_timestamp(value: Option<&Value>) -> Option<String> {
    let value = value?;
    if let Some(ms) = json_number_to_epoch_ms(value) {
        return Some(format_epoch_ms_rfc3339(ms));
    }
    let s = value.as_str()?;
    let secs = parse_iso8601(s)?;
    if !secs.is_finite() || secs < 0.0 {
        return None;
    }
    let ms = (secs * 1000.0).round() as i64;
    (0..=MAX_EPOCH_MS)
        .contains(&ms)
        .then(|| format_epoch_ms_rfc3339(ms))
}

fn path_mtime_pruned(path: &Path, since: Option<f64>) -> bool {
    let Some(cutoff) = since else {
        return false;
    };
    match std::fs::metadata(path).and_then(|meta| meta.modified()) {
        Ok(mtime) => match mtime.duration_since(UNIX_EPOCH) {
            Ok(d) => d.as_secs_f64() < cutoff,
            Err(_) => false,
        },
        Err(_) => false,
    }
}

fn mtime_pruned(entry: &DirEntry, since: Option<f64>) -> bool {
    let cutoff = match since {
        Some(c) => c,
        None => return false,
    };
    // and_then folds the unreadable-metadata and no-mtime failures into one
    // arm (reachable when the entry is deleted after listing); a pre-epoch
    // mtime fails duration_since. All failures err on the side of inclusion.
    match entry.metadata().and_then(|meta| meta.modified()) {
        Ok(mtime) => match mtime.duration_since(UNIX_EPOCH) {
            Ok(d) => d.as_secs_f64() < cutoff,
            Err(_) => false,
        },
        Err(_) => false,
    }
}

/// Walk parents (`<root>/<slug>/<sid>.jsonl`) and subagents
/// (`<root>/<slug>/<session>/subagents/agent-*.jsonl`) per SPEC "Discovery"
/// under `search`. A subagent file reports session_id = its enclosing
/// session directory's name (the parent session), so its hits group with
/// the parent in sessions_matched.
fn discover_files(
    roots: &[TranscriptRoot],
    since: Option<f64>,
    cwd: Option<&CwdFilter>,
) -> Vec<DiscoveredFile> {
    let mut files: Vec<DiscoveredFile> = Vec::new();
    let mut claimed: HashSet<crate::transcript::SessionKey> = HashSet::new();
    let mut seen_kimi_wires: HashSet<String> = HashSet::new();
    for root in roots {
        if root.format == TranscriptFormat::KimiCode {
            discover_kimi_files(root, since, cwd, &mut seen_kimi_wires, &mut files);
            continue;
        }
        if root.format == TranscriptFormat::QwenCode {
            discover_qwen_files(root, since, &mut files);
            continue;
        }
        if root.format == TranscriptFormat::Codex {
            discover_codex_files(root, since, cwd, &mut files);
            continue;
        }
        let mut skipped_suffixes: u64 = 0;
        let host_root = root.path.display().to_string();
        let slug_entries = match read_dir(&root.path) {
            Ok(e) => e,
            Err(_) => continue,
        };
        for slug_entry in slug_entries.flatten() {
            if !slug_entry.file_type().map(|t| t.is_dir()).unwrap_or(false) {
                continue;
            }
            let slug = slug_entry.file_name().to_string_lossy().to_string();
            let entries = match read_dir(slug_entry.path()) {
                Ok(e) => e,
                Err(_) => continue,
            };
            // file_type() on a freshly-listed entry fails only on a
            // filesystem race; fold that failure into the iterator filter.
            for (entry, file_type) in entries
                .flatten()
                .filter_map(|entry| entry.file_type().ok().map(|t| (entry, t)))
            {
                if file_type.is_file() {
                    let name = entry.file_name();
                    let name = name.to_string_lossy();
                    let Some(session_id) = crate::archive::parent_session_id(&name) else {
                        skipped_suffixes += 1;
                        continue;
                    };
                    if mtime_pruned(&entry, since) {
                        continue;
                    }
                    let key = (slug.clone(), session_id.to_string(), None);
                    if !claimed.insert(key) {
                        continue;
                    }
                    files.push(DiscoveredFile {
                        path: entry.path(),
                        slug: slug.clone(),
                        session_id: session_id.to_string(),
                        host_root: host_root.clone(),
                        format: TranscriptFormat::ClaudeCode,
                        session_title: None,
                        session_created_at: None,
                        session_updated_at: None,
                    });
                } else if file_type.is_dir() {
                    let sid = entry.file_name().to_string_lossy().to_string();
                    let sub_entries = match read_dir(entry.path().join("subagents")) {
                        Ok(e) => e,
                        Err(_) => continue,
                    };
                    for sub in sub_entries.flatten() {
                        if !sub.file_type().map(|t| t.is_file()).unwrap_or(false) {
                            continue;
                        }
                        let sub_name = sub.file_name();
                        let sub_name = sub_name.to_string_lossy();
                        let Some(agent_id) = crate::archive::subagent_agent_id(&sub_name) else {
                            skipped_suffixes += 1;
                            continue;
                        };
                        if mtime_pruned(&sub, since) {
                            continue;
                        }
                        let key = (slug.clone(), sid.clone(), Some(agent_id.to_string()));
                        if !claimed.insert(key) {
                            continue;
                        }
                        files.push(DiscoveredFile {
                            path: sub.path(),
                            slug: slug.clone(),
                            session_id: sid.clone(),
                            host_root: host_root.clone(),
                            format: TranscriptFormat::ClaudeCode,
                            session_title: None,
                            session_created_at: None,
                            session_updated_at: None,
                        });
                    }
                }
            }
        }
        if root.from_archive && skipped_suffixes > 0 {
            let _ = writeln!(
                std::io::stderr(),
                "walker: {}: skipped {} files with an unrecognized suffix",
                root.path.display(),
                skipped_suffixes
            );
        }
    }
    files
}

fn discover_qwen_files(root: &TranscriptRoot, since: Option<f64>, files: &mut Vec<DiscoveredFile>) {
    for project in codex_directory_entries(&root.path) {
        if !project
            .file_type()
            .map(|kind| kind.is_dir())
            .unwrap_or(false)
        {
            continue;
        }
        let slug = project.file_name().to_string_lossy().into_owned();
        for entry in codex_directory_entries(&project.path().join("chats")) {
            if !entry
                .file_type()
                .map(|kind| kind.is_file())
                .unwrap_or(false)
                || mtime_pruned(&entry, since)
            {
                continue;
            }
            let name = entry.file_name().to_string_lossy().into_owned();
            let Some(session_id) = name.strip_suffix(".jsonl") else {
                continue;
            };
            files.push(DiscoveredFile {
                path: entry.path(),
                slug: slug.clone(),
                session_id: session_id.to_string(),
                host_root: root.path.display().to_string(),
                format: TranscriptFormat::QwenCode,
                session_title: None,
                session_created_at: None,
                session_updated_at: None,
            });
        }
    }
}

#[derive(Default)]
struct KimiState {
    id: Option<String>,
    cwd: Option<String>,
    title: Option<String>,
    created_at: Option<String>,
    updated_at: Option<String>,
}

fn non_empty_str<'a>(value: &'a Value, key: &str) -> Option<&'a str> {
    value.get(key).and_then(Value::as_str).filter(|s| !s.is_empty())
}

fn read_kimi_state(session_dir: &Path) -> KimiState {
    let Ok(body) = std::fs::read_to_string(session_dir.join("state.json")) else {
        return KimiState::default();
    };
    let Ok(parsed) = serde_json::from_str::<Value>(&body) else {
        return KimiState::default();
    };
    KimiState {
        id: non_empty_str(&parsed, "id").map(str::to_string),
        cwd: non_empty_str(&parsed, "cwd")
            .or_else(|| non_empty_str(&parsed, "workDir"))
            .map(str::to_string),
        title: non_empty_str(&parsed, "title").map(str::to_string),
        created_at: parse_kimi_state_timestamp(parsed.get("createdAt")),
        updated_at: parse_kimi_state_timestamp(parsed.get("updatedAt")),
    }
}

struct KimiDiscoveryCtx<'a> {
    host_root: &'a str,
    since: Option<f64>,
    cwd_filter: Option<&'a CwdFilter>,
    seen_wires: &'a mut HashSet<String>,
    files: &'a mut Vec<DiscoveredFile>,
}

fn collect_kimi_session_wires(
    session_dir: &Path,
    session_id: &str,
    cwd: &str,
    state: &KimiState,
    ctx: &mut KimiDiscoveryCtx<'_>,
) {
    if ctx.cwd_filter.is_some_and(|filter| !filter.matches(cwd)) {
        return;
    }
    for agent_dir in codex_directory_entries(&session_dir.join("agents")) {
        if !agent_dir.file_type().map(|k| k.is_dir()).unwrap_or(false) {
            continue;
        }
        let wire_path = agent_dir.path().join("wire.jsonl");
        if !std::fs::symlink_metadata(&wire_path)
            .map(|m| m.is_file())
            .unwrap_or(false)
        {
            continue;
        }
        if path_mtime_pruned(&wire_path, ctx.since) {
            continue;
        }
        let key = std::fs::canonicalize(&wire_path)
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|_| wire_path.to_string_lossy().into_owned());
        if !ctx.seen_wires.insert(key) {
            continue;
        }
        ctx.files.push(DiscoveredFile {
            path: wire_path,
            slug: cwd.to_string(),
            session_id: session_id.to_string(),
            host_root: ctx.host_root.to_string(),
            format: TranscriptFormat::KimiCode,
            session_title: state.title.clone(),
            session_created_at: state.created_at.clone(),
            session_updated_at: state.updated_at.clone(),
        });
    }
}

fn discover_kimi_files(
    root: &TranscriptRoot,
    since: Option<f64>,
    cwd_filter: Option<&CwdFilter>,
    seen_wires: &mut HashSet<String>,
    files: &mut Vec<DiscoveredFile>,
) {
    let host_root = root.path.display().to_string();
    let mut ctx = KimiDiscoveryCtx {
        host_root: &host_root,
        since,
        cwd_filter,
        seen_wires,
        files,
    };
    if let Ok(index_body) = std::fs::read_to_string(root.path.join("session_index.jsonl")) {
        for line in index_body.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let Ok(row) = serde_json::from_str::<Value>(trimmed) else {
                continue;
            };
            let Some(session_id) = non_empty_str(&row, "sessionId") else {
                continue;
            };
            let Some(session_dir_str) = non_empty_str(&row, "sessionDir") else {
                continue;
            };
            let session_dir = Path::new(session_dir_str);
            if !session_dir.is_dir() {
                continue;
            }
            let state = read_kimi_state(session_dir);
            let cwd = state
                .cwd
                .as_deref()
                .or_else(|| non_empty_str(&row, "workDir"))
                .unwrap_or("");
            collect_kimi_session_wires(session_dir, session_id, cwd, &state, &mut ctx);
        }
    }
    for wd_dir in codex_directory_entries(&root.path.join("sessions")) {
        if !wd_dir.file_type().map(|k| k.is_dir()).unwrap_or(false) {
            continue;
        }
        for session_entry in codex_directory_entries(&wd_dir.path()) {
            if !session_entry.file_type().map(|k| k.is_dir()).unwrap_or(false) {
                continue;
            }
            let name = session_entry.file_name();
            let name = name.to_string_lossy();
            let Some(suffix) = name.strip_prefix("session_").filter(|s| !s.is_empty()) else {
                continue;
            };
            let session_dir = session_entry.path();
            let state = read_kimi_state(&session_dir);
            let session_id = state.id.as_deref().unwrap_or(suffix);
            let cwd = state.cwd.as_deref().unwrap_or("");
            collect_kimi_session_wires(&session_dir, session_id, cwd, &state, &mut ctx);
        }
    }
}

fn discover_codex_files(
    root: &TranscriptRoot,
    since: Option<f64>,
    cwd_filter: Option<&CwdFilter>,
    files: &mut Vec<DiscoveredFile>,
) {
    for year in codex_directory_entries(&root.path)
        .into_iter()
        .filter(|entry| {
            entry.file_type().map(|kind| kind.is_dir()).unwrap_or(false)
                && is_codex_date_component(entry, 4)
        })
    {
        for month in codex_directory_entries(&year.path())
            .into_iter()
            .filter(|entry| {
                entry.file_type().map(|kind| kind.is_dir()).unwrap_or(false)
                    && is_codex_date_component(entry, 2)
            })
        {
            for day in codex_directory_entries(&month.path())
                .into_iter()
                .filter(|entry| {
                    entry.file_type().map(|kind| kind.is_dir()).unwrap_or(false)
                        && is_codex_date_component(entry, 2)
                })
            {
                for rollout in codex_directory_entries(&day.path())
                    .into_iter()
                    .filter(|entry| {
                        entry
                            .file_type()
                            .map(|kind| kind.is_file())
                            .unwrap_or(false)
                    })
                {
                    let name = rollout.file_name();
                    let name = name.to_string_lossy();
                    if !name.starts_with("rollout-")
                        || !name.ends_with(".jsonl")
                        || mtime_pruned(&rollout, since)
                    {
                        continue;
                    }
                    let Some((session_id, cwd)) = read_codex_session_meta(&rollout.path()) else {
                        continue;
                    };
                    if cwd_filter.is_some_and(|filter| !filter.matches(&cwd)) {
                        continue;
                    }
                    files.push(DiscoveredFile {
                        path: rollout.path(),
                        slug: cwd,
                        session_id,
                        host_root: root.path.display().to_string(),
                        format: TranscriptFormat::Codex,
                        session_title: None,
                        session_created_at: None,
                        session_updated_at: None,
                    });
                }
            }
        }
    }
}

fn is_codex_date_component(entry: &DirEntry, expected_length: usize) -> bool {
    let name = entry.file_name();
    let bytes = name.as_encoded_bytes();
    bytes.len() == expected_length && bytes.iter().all(u8::is_ascii_digit)
}

fn read_codex_session_meta(path: &Path) -> Option<(String, String)> {
    let file = std::fs::File::open(path).ok()?;
    let mut first = String::new();
    if BufReader::new(file).read_line(&mut first).ok()? == 0 {
        return None;
    }
    let meta: Value = serde_json::from_str(&first).ok()?;
    if meta.get("type").and_then(Value::as_str) != Some("session_meta") {
        return None;
    }
    let payload = meta.get("payload")?;
    let cwd = payload.get("cwd").and_then(Value::as_str)?;
    let session_id = payload
        .get("session_id")
        .or_else(|| payload.get("id"))
        .and_then(Value::as_str)?;
    Some((session_id.to_string(), cwd.to_string()))
}

#[derive(Deserialize)]
struct RecordedDirectory {
    cwd: Option<String>,
}

/// True when any record of a Claude or Qwen transcript carries a top-level
/// `cwd` naming the filter's directory. Reads the whole file through the
/// archive-aware reader, independent of the literal-text prefilter.
fn transcript_records_directory(path: &Path, filter: &CwdFilter) -> bool {
    let Some(data) = crate::archive::read_transcript(path) else {
        return false;
    };
    data.split(|&byte| byte == b'\n').any(|raw| {
        memchr::memmem::find(raw, b"\"cwd\"").is_some()
            && std::str::from_utf8(raw)
                .ok()
                .and_then(|line| serde_json::from_str::<RecordedDirectory>(line.trim()).ok())
                .and_then(|record| record.cwd)
                .is_some_and(|recorded| filter.matches(&recorded))
    })
}

fn codex_directory_entries(path: &Path) -> Vec<DirEntry> {
    read_dir(path)
        .map(|entries| entries.flatten().collect())
        .unwrap_or_default()
}

/// Raw-byte necessary-condition check for literal (non --regex) patterns,
/// applied to a whole file's bytes before any JSON parsing. A file is skipped
/// only when the raw bytes neither contain the pattern nor could decode to it:
/// - JSON may spell any character as `\uXXXX` (and `/` as `\/`), so a file
///   that escapes a character of the pattern is always parsed;
/// - no filter is built for a non-ASCII pattern, one holding `"`, `\` or
///   control bytes, or, under --include-tool-blocks, JSON punctuation, which
///   can span whitespace that compacting a tool_use input removes. (A number
///   that compacting respells, such as `1e2`, is still only matched raw.)
///
/// False positives only cost a normal parse, never an output change.
enum PreFilter {
    // Boxed: Finder embeds its searcher tables and would otherwise dwarf the
    // other variant (clippy::large_enum_variant).
    CaseSensitive(Box<memchr::memmem::Finder<'static>>),
    /// `lower` is the pattern lowercased. `fold_hazard` is set when the
    /// pattern contains k/s (either case): under Unicode simple case folding
    /// those also match U+212A KELVIN SIGN / U+017F LONG S, whose UTF-8 lead
    /// bytes are 0xE2/0xC5 - when the haystack contains either lead byte the
    /// filter passes the file through rather than risk a false negative.
    /// (Same edge Go locks with TestSearchMatcherFastPathParity.)
    AsciiInsensitive {
        lower: Vec<u8>,
        fold_hazard: bool,
    },
}

impl PreFilter {
    fn build(args: &SearchArgs) -> Option<PreFilter> {
        if args.regex {
            return None;
        }
        let bytes = args.pattern.as_bytes();
        if bytes.is_empty()
            || bytes
                .iter()
                .any(|&b| !b.is_ascii() || b == b'"' || b == b'\\' || b.is_ascii_control())
        {
            return None;
        }
        if args.include_tool_blocks && bytes.iter().any(|b| b"{}[],:".contains(b)) {
            return None;
        }
        if args.case_sensitive {
            return Some(PreFilter::CaseSensitive(Box::new(
                memchr::memmem::Finder::new(bytes).into_owned(),
            )));
        }
        let fold_hazard = bytes
            .iter()
            .any(|&b| matches!(b, b'k' | b'K' | b's' | b'S'));
        Some(PreFilter::AsciiInsensitive {
            lower: args.pattern.to_ascii_lowercase().into_bytes(),
            fold_hazard,
        })
    }

    fn contains(&self, hay: &[u8]) -> bool {
        self.contains_raw(hay) || self.escapes_pattern_character(hay)
    }

    fn contains_raw(&self, hay: &[u8]) -> bool {
        match self {
            PreFilter::CaseSensitive(finder) => finder.find(hay).is_some(),
            PreFilter::AsciiInsensitive { lower, fold_hazard } => {
                contains_ascii_ci(hay, lower)
                    || (*fold_hazard && memchr::memchr2(0xE2, 0xC5, hay).is_some())
            }
        }
    }

    /// True when `hay` spells a character the pattern could match as a JSON
    /// escape, so the decoded text can match although the raw bytes do not.
    fn escapes_pattern_character(&self, hay: &[u8]) -> bool {
        let (needle, case_sensitive) = match self {
            PreFilter::CaseSensitive(finder) => (finder.needle(), true),
            PreFilter::AsciiInsensitive { lower, .. } => (lower.as_slice(), false),
        };
        if needle.contains(&b'/') && memchr::memmem::find(hay, br"\/").is_some() {
            return true;
        }
        memchr::memmem::find_iter(hay, br"\u").any(|at| {
            let Some(code_point) = hay
                .get(at + 2..at + 6)
                .and_then(|digits| std::str::from_utf8(digits).ok())
                .and_then(|digits| u32::from_str_radix(digits, 16).ok())
            else {
                return false;
            };
            match u8::try_from(code_point) {
                Ok(byte) if byte.is_ascii() => needle.contains(&if case_sensitive {
                    byte
                } else {
                    byte.to_ascii_lowercase()
                }),
                // KELVIN SIGN and LONG S case-fold to `k` and `s`.
                _ => {
                    !case_sensitive
                        && (code_point == 0x212A && needle.contains(&b'k')
                            || code_point == 0x17F && needle.contains(&b's'))
                }
            }
        })
    }
}

/// Allocation-free ASCII case-insensitive substring scan: SIMD memchr on the
/// first byte (both cases), then a window compare at each candidate.
fn contains_ascii_ci(hay: &[u8], lower: &[u8]) -> bool {
    let n = lower.len();
    if n == 0 || hay.len() < n {
        return false;
    }
    let b0 = lower[0];
    let b0_upper = b0.to_ascii_uppercase();
    let last_start = hay.len() - n;
    let candidate_hits = |i: usize| hay[i..i + n].eq_ignore_ascii_case(lower);
    if b0 == b0_upper {
        for i in memchr::memchr_iter(b0, hay) {
            if i > last_start {
                break;
            }
            if candidate_hits(i) {
                return true;
            }
        }
    } else {
        for i in memchr::memchr2_iter(b0, b0_upper, hay) {
            if i > last_start {
                break;
            }
            if candidate_hits(i) {
                return true;
            }
        }
    }
    false
}

fn build_pattern_regex(args: &SearchArgs) -> Result<Regex, String> {
    let body = if args.regex {
        args.pattern.clone()
    } else {
        regex::escape(&args.pattern)
    };
    let full = if args.case_sensitive {
        body
    } else {
        format!("(?i){}", body)
    };
    Regex::new(&full).map_err(|e| format!("bad regex: {e}"))
}

// Find all non-overlapping match ranges within `text`. Returns byte offsets.
fn find_all_matches(re: &Regex, text: &str) -> Vec<(usize, usize)> {
    re.find_iter(text).map(|m| (m.start(), m.end())).collect()
}

fn nudge_char_boundary(text: &str, mut idx: usize) -> usize {
    while idx < text.len() && !text.is_char_boundary(idx) {
        idx += 1;
    }
    idx
}

// Nudge `cut` outward toward the nearest whitespace within ±max_nudge bytes,
// favoring the direction given (negative = left/decrease, positive = right).
fn nudge_to_whitespace(text: &str, cut: usize, direction: i32, max_nudge: usize) -> usize {
    if cut == 0 || cut == text.len() {
        return cut;
    }
    let bytes = text.as_bytes();
    if direction < 0 {
        // Walk left up to max_nudge looking for whitespace.
        let lo = cut.saturating_sub(max_nudge);
        for i in (lo..cut).rev() {
            if text.is_char_boundary(i) && bytes[i].is_ascii_whitespace() {
                return i + 1;
            }
        }
    } else {
        let hi = (cut + max_nudge).min(text.len());
        for (i, &b) in bytes.iter().enumerate().take(hi).skip(cut) {
            if text.is_char_boundary(i) && b.is_ascii_whitespace() {
                return i;
            }
        }
    }
    cut
}

fn make_snippet(text: &str, first_match: (usize, usize), snippet_chars: u32) -> String {
    let half = (snippet_chars / 2) as usize;
    let (mstart, mend) = first_match;
    let raw_lo = mstart.saturating_sub(half);
    let raw_hi = (mend + half).min(text.len());
    let lo = nudge_char_boundary(text, raw_lo);
    let hi = nudge_char_boundary(text, raw_hi);
    // Only nudge to whitespace if we actually clipped on that side.
    let lo = if lo > 0 {
        nudge_to_whitespace(text, lo, -1, 20)
    } else {
        lo
    };
    let hi = if hi < text.len() {
        nudge_to_whitespace(text, hi, 1, 20)
    } else {
        hi
    };
    let lo = nudge_char_boundary(text, lo);
    let hi = nudge_char_boundary(text, hi);
    text[lo..hi].to_string()
}

struct Hit {
    timestamp: f64, // for sorting; not emitted
    timestamp_str: String,
    session_id: String,
    cwd_slug: String,
    host_root: String,
    file_path: String,
    line_number: u32,
    role: String,
    snippet: String,
    match_offsets: Vec<(usize, usize)>,
    context_before: Vec<ContextTurn>,
    context_after: Vec<ContextTurn>,
    session_title: Option<String>,
    session_created_at: Option<String>,
    session_updated_at: Option<String>,
}

/// The emitted `file_path`: `path` cleaned lexically (SPEC "`file_path`
/// spelling"), as Go's `filepath.Clean` does, without touching the filesystem.
fn clean_file_path(path: &Path) -> String {
    use std::path::Component;
    let mut kept: Vec<Component> = Vec::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => match kept.last() {
                Some(Component::Normal(_)) => {
                    kept.pop();
                }
                Some(Component::RootDir) => {}
                _ => kept.push(component),
            },
            _ => kept.push(component),
        }
    }
    let cleaned = kept.iter().collect::<PathBuf>().display().to_string();
    if cfg!(windows) {
        cleaned.replace('/', "\\")
    } else {
        cleaned
    }
}

/// Newest first, then session id, line number and file path (SPEC "Ordering").
/// The path is compared bytewise, as a string rather than by path component, and
/// makes the order total: one session can sit under several project folders.
fn compare_hits(left: &Hit, right: &Hit) -> std::cmp::Ordering {
    right
        .timestamp
        .partial_cmp(&left.timestamp)
        .unwrap_or(std::cmp::Ordering::Equal)
        .then_with(|| left.session_id.cmp(&right.session_id))
        .then_with(|| left.line_number.cmp(&right.line_number))
        .then_with(|| left.file_path.cmp(&right.file_path))
}

struct ContextTurn {
    role: String,
    text: String,
    timestamp: String,
}

fn role_matches(filter: Role, role: &str) -> bool {
    matches!(
        (filter, role),
        (Role::Both, _) | (Role::User, "user") | (Role::Assistant, "assistant")
    )
}

fn build_context_turns(
    messages: &[ScanMessage],
    hit_idx: usize,
    context_n: u32,
) -> (Vec<ContextTurn>, Vec<ContextTurn>) {
    if context_n == 0 {
        return (vec![], vec![]);
    }
    let n = context_n as usize;
    let before: Vec<ContextTurn> = (hit_idx.saturating_sub(n)..hit_idx)
        .map(|i| ContextTurn {
            role: messages[i].role.clone(),
            text: messages[i].text_default.clone(),
            timestamp: messages[i].timestamp_str.clone(),
        })
        .collect();
    let end = (hit_idx + 1 + n).min(messages.len());
    let after: Vec<ContextTurn> = (hit_idx + 1..end)
        .map(|i| ContextTurn {
            role: messages[i].role.clone(),
            text: messages[i].text_default.clone(),
            timestamp: messages[i].timestamp_str.clone(),
        })
        .collect();
    (before, after)
}

fn process_file(
    file: &DiscoveredFile,
    args: &SearchArgs,
    re: &Regex,
    prefilter: Option<&PreFilter>,
) -> Vec<Hit> {
    let messages = scan_file(
        &file.path,
        file.format,
        args.include_queue_ops,
        args.include_tool_blocks,
        prefilter,
    );
    let mut hits: Vec<Hit> = Vec::new();
    for (idx, m) in messages.iter().enumerate() {
        if !role_matches(args.role, &m.role) {
            continue;
        }
        if !args.include_tool_blocks && m.is_only_tool_blocks {
            continue;
        }
        if let Some(ts) = m.timestamp {
            if let Some(s) = args.since {
                if ts < s {
                    continue;
                }
            }
            if let Some(u) = args.until {
                if ts > u {
                    continue;
                }
            }
        } else if args.since.is_some() || args.until.is_some() {
            // No parseable timestamp + a time filter → skip (safer than including).
            continue;
        }
        let searchable_text = if args.include_tool_blocks {
            &m.text_with_tools
        } else {
            &m.text_default
        };
        if searchable_text.is_empty() {
            continue;
        }
        let matches = find_all_matches(re, searchable_text);
        if matches.is_empty() {
            continue;
        }
        let snippet = make_snippet(searchable_text, matches[0], args.snippet_chars);
        // Match offsets are snippet-relative; re-find inside the snippet so
        // any matches that fall within the window (not just the first) are
        // captured. The first match is always wholly inside the snippet
        // because the window is centered on it.
        let snippet_matches = find_all_matches(re, &snippet);
        let (context_before, context_after) = build_context_turns(&messages, idx, args.context);
        hits.push(Hit {
            timestamp: m.timestamp.unwrap_or(0.0),
            timestamp_str: m.timestamp_str.clone(),
            session_id: file.session_id.clone(),
            cwd_slug: file.slug.clone(),
            host_root: file.host_root.clone(),
            file_path: clean_file_path(&file.path),
            line_number: m.line_number,
            role: m.role.clone(),
            snippet,
            match_offsets: snippet_matches,
            context_before,
            context_after,
            session_title: file.session_title.clone(),
            session_created_at: file.session_created_at.clone(),
            session_updated_at: file.session_updated_at.clone(),
        });
    }
    hits
}

fn hit_to_json(h: &Hit) -> Value {
    let mut obj = json!({
        "type": "hit",
        "session_id": h.session_id,
        "cwd_slug": h.cwd_slug,
        "host_root": h.host_root,
        "file_path": h.file_path,
        "line_number": h.line_number,
        "timestamp": h.timestamp_str,
        "role": h.role,
        "snippet": h.snippet,
        "match_offsets": h.match_offsets.iter()
            .map(|(a, b)| json!([a, b]))
            .collect::<Vec<_>>(),
        "context_before": h.context_before.iter()
            .map(|t| json!({"role": t.role, "text": t.text, "timestamp": t.timestamp}))
            .collect::<Vec<_>>(),
        "context_after": h.context_after.iter()
            .map(|t| json!({"role": t.role, "text": t.text, "timestamp": t.timestamp}))
            .collect::<Vec<_>>(),
    });
    if let Some(map) = obj.as_object_mut() {
        if let Some(title) = &h.session_title {
            map.insert("session_title".into(), json!(title));
        }
        if let Some(created) = &h.session_created_at {
            map.insert("session_created_at".into(), json!(created));
        }
        if let Some(updated) = &h.session_updated_at {
            map.insert("session_updated_at".into(), json!(updated));
        }
    }
    obj
}

/// Aggregate counters for a completed search, shared by the JSON-summary and
/// pretty-print output paths (replaces a 6-arg group threaded through both).
struct SearchSummary {
    total_hits: usize,
    sessions_matched: usize,
    roots_walked: usize,
    files_walked: usize,
    truncated: bool,
    elapsed_ms: u64,
}

fn summary_json(summary: &SearchSummary) -> Value {
    json!({
        "type": "summary",
        "hits": summary.total_hits,
        "sessions_matched": summary.sessions_matched,
        "roots_walked": summary.roots_walked,
        "files_walked": summary.files_walked,
        "truncated": summary.truncated,
        "elapsed_ms": summary.elapsed_ms,
    })
}

fn json_line(value: &Value) -> String {
    let json = value.to_string();
    let mut ascii = String::with_capacity(json.len());
    for character in json.chars() {
        if character.is_ascii() {
            ascii.push(character);
            continue;
        }
        let mut units = [0; 2];
        for unit in character.encode_utf16(&mut units) {
            let _ = std::fmt::Write::write_fmt(&mut ascii, format_args!("\\u{unit:04x}"));
        }
    }
    ascii
}

fn write_jsonl(hits: &[Hit], summary: &Value, suppress_hits: bool) {
    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    if !suppress_hits {
        for h in hits {
            let _ = writeln!(out, "{}", json_line(&hit_to_json(h)));
        }
    }
    let _ = writeln!(out, "{}", json_line(summary));
}

fn write_pretty(hits: &[Hit], summary: &SearchSummary, suppress_hits: bool) {
    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    if !suppress_hits {
        for h in hits {
            let _ = writeln!(
                out,
                "[{}] cwd={} role={} session={}",
                h.timestamp_str, h.cwd_slug, h.role, h.session_id
            );
            let _ = writeln!(out, "  {}:{}", h.file_path, h.line_number);
            for t in &h.context_before {
                let _ = writeln!(out, "  before: {}", truncate(&t.text, 120));
            }
            // match_offsets come from re-running the matcher on a snippet
            // built around the first match, so they are always present and
            // in-bounds; SPEC omits the snippet line otherwise.
            if let Some((mstart, mend)) = h.match_offsets.first() {
                let pre = &h.snippet[..(*mstart).min(h.snippet.len())];
                let mid = &h.snippet[*mstart..(*mend).min(h.snippet.len())];
                let post = &h.snippet[(*mend).min(h.snippet.len())..];
                let _ = writeln!(out, "  >>> {}[{}]{} <<<", pre, mid, post);
            }
            for t in &h.context_after {
                let _ = writeln!(out, "  after:  {}", truncate(&t.text, 120));
            }
            let _ = writeln!(out);
        }
    }
    let _ = writeln!(
        out,
        "{} hits in {} sessions across {} roots ({} files). truncated={} elapsed {}ms.",
        summary.total_hits,
        summary.sessions_matched,
        summary.roots_walked,
        summary.files_walked,
        summary.truncated,
        summary.elapsed_ms
    );
}

fn truncate(s: &str, max: usize) -> String {
    if s.len() <= max {
        s.to_string()
    } else {
        let mut cut = max;
        while cut > 0 && !s.is_char_boundary(cut) {
            cut -= 1;
        }
        format!("{}…", &s[..cut])
    }
}

/// Keeps Codex files (already matched on their session metadata) and the
/// Claude and Qwen files whose records name the filter's directory.
fn select_by_recorded_directory(
    files: Vec<DiscoveredFile>,
    filter: &CwdFilter,
) -> Vec<DiscoveredFile> {
    files
        .into_par_iter()
        .filter(|file| {
            matches!(
                file.format,
                TranscriptFormat::Codex | TranscriptFormat::KimiCode
            ) || transcript_records_directory(&file.path, filter)
        })
        .collect()
}

pub fn run(raw: &[String]) {
    #[expect(
        clippy::disallowed_methods,
        reason = "feeds only the elapsed_ms output field the harness strips"
    )]
    let started = Instant::now();
    let args = match parse_args(raw) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("walker: search: {e}");
            std::process::exit(2);
        }
    };

    let re = match build_pattern_regex(&args) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("walker: search: {e}");
            std::process::exit(2);
        }
    };
    let prefilter = PreFilter::build(&args);

    let roots = walker_roots::resolve_search_roots(
        args.projects_root.clone(),
        &args.extra_projects_roots,
        &args.archive_roots,
        args.read_config,
    );
    let roots: Vec<TranscriptRoot> = roots
        .into_iter()
        .filter(|root| {
            args.transcript_format
                .is_none_or(|format| root.format == format)
        })
        .collect();
    let mut files = discover_files(&roots, args.since, args.cwd.as_ref());
    if let Some(filter) = &args.cwd {
        files = select_by_recorded_directory(files, filter);
        if files.is_empty() && roots.iter().any(|root| read_dir(&root.path).is_ok()) {
            eprintln!(
                "walker: search: no transcript under the reachable roots records a working directory matching --cwd {}",
                filter.spelling
            );
        }
    }
    let files_walked = files.len();
    let roots_walked = roots.len();

    // Parallel per-file scan. Work unit = one file; each rayon task returns a
    // local Vec<Hit> which we concat via reduce. The sort below restores the
    // deterministic ordering required by SPEC. regex::Regex is Send+Sync for
    // read-only matching, and serde_json::from_str is per-call thread-safe,
    // so the shared `re` is fine. Each file carries its own host_root (the
    // root it was discovered under). Mirrors the cost-mode pattern in
    // main.rs::run_cost.
    let workers = std::cmp::min(
        8,
        std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4),
    );
    let pool = rayon::ThreadPoolBuilder::new()
        .num_threads(workers)
        .build()
        .expect("rayon pool");

    let mut hits: Vec<Hit> = pool.install(|| {
        files
            .par_iter()
            .map(|f| process_file(f, &args, &re, prefilter.as_ref()))
            .reduce(Vec::new, |mut acc, mut next| {
                if acc.is_empty() {
                    next
                } else {
                    acc.append(&mut next);
                    acc
                }
            })
    });

    hits.sort_by(compare_hits);

    // sessions_matched is counted BEFORE truncation: how many distinct sessions
    // had any matching message at all.
    let sessions_matched = hits
        .iter()
        .map(|h| (h.cwd_slug.as_str(), h.session_id.as_str()))
        .collect::<HashSet<_>>()
        .len();

    let total_unfiltered = hits.len();
    let truncated = total_unfiltered > args.limit as usize;
    if truncated {
        hits.truncate(args.limit as usize);
    }

    let elapsed_ms = started.elapsed().as_millis() as u64;
    let summary_stats = SearchSummary {
        total_hits: if args.count_only {
            total_unfiltered
        } else {
            hits.len()
        },
        sessions_matched,
        roots_walked,
        files_walked,
        truncated,
        elapsed_ms,
    };

    match args.format {
        Format::Jsonl => write_jsonl(&hits, &summary_json(&summary_stats), args.count_only),
        Format::Pretty => write_pretty(&hits, &summary_stats, args.count_only),
    }

    if truncated {
        eprintln!(
            "walker: search: truncated to --limit={} (had {} total); narrow with --since",
            args.limit, total_unfiltered
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::time::SystemTime;

    #[test]
    fn file_paths_are_cleaned_lexically() {
        let cases = [
            ("./root/proj/s.jsonl", "root/proj/s.jsonl"),
            ("root//proj/./s.jsonl", "root/proj/s.jsonl"),
            ("root/proj/../proj/s.jsonl", "root/proj/s.jsonl"),
            ("../../root/s.jsonl", "../../root/s.jsonl"),
            ("/../root/s.jsonl", "/root/s.jsonl"),
        ];
        for (spelled, cleaned) in cases {
            let expected = cleaned.replace('/', std::path::MAIN_SEPARATOR_STR);
            assert_eq!(clean_file_path(Path::new(spelled)), expected, "{spelled}");
        }
    }

    #[test]
    fn hits_order_by_time_session_line_then_bytewise_path() {
        let hit = |timestamp, session: &str, line_number, path: &str| Hit {
            timestamp,
            timestamp_str: String::new(),
            session_id: session.to_string(),
            cwd_slug: String::new(),
            host_root: String::new(),
            file_path: path.to_string(),
            line_number,
            role: String::new(),
            snippet: String::new(),
            match_offsets: Vec::new(),
            context_before: Vec::new(),
            context_after: Vec::new(),
            session_title: None,
            session_created_at: None,
            session_updated_at: None,
        };
        let ordered = [
            hit(2.0, "b", 2, "root/proj-old/s.jsonl"),
            hit(2.0, "b", 2, "root/proj/s.jsonl"),
            hit(2.0, "b", 3, "root/a/s.jsonl"),
            hit(2.0, "c", 1, "root/a/s.jsonl"),
            hit(1.0, "a", 1, "root/a/s.jsonl"),
        ];
        for pair in ordered.windows(2) {
            assert_eq!(compare_hits(&pair[0], &pair[1]), std::cmp::Ordering::Less);
            assert_eq!(
                compare_hits(&pair[1], &pair[0]),
                std::cmp::Ordering::Greater
            );
        }
    }

    fn tempdir_path(suffix: &str) -> PathBuf {
        let mut p = std::env::temp_dir();
        let pid = std::process::id();
        #[expect(
            clippy::disallowed_methods,
            reason = "unique temporary directory name; no behaviour depends on the time"
        )]
        let nanos = std::time::SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        p.push(format!("rust-search-test-{suffix}-{pid}-{nanos}"));
        fs::create_dir_all(&p).unwrap();
        p
    }

    fn filter(value: &str) -> CwdFilter {
        CwdFilter::parse(value, Some("/work/base")).expect("readable path")
    }

    fn key_of(value: &str) -> String {
        let filter = filter(value);
        assert_eq!(filter.keys.len(), 1);
        filter.keys[0].clone()
    }

    #[test]
    fn windows_paths_ignore_separator_style_case_and_trailing_separators() {
        let recorded = r"C:\Dev\Example\Project";
        for spelling in [
            r"C:\Dev\Example\Project",
            "C:/Dev/Example/Project",
            r"c:\dev\example\project",
            r"C:\Dev\Example\Project\",
            "C:/Dev/Example/Project//",
            r"C:\Dev\Example\other\..\.\Project",
        ] {
            assert!(filter(spelling).matches(recorded), "{spelling}");
        }
        assert!(!filter(r"C:\Dev\Example").matches(recorded));
        assert!(!filter(r"D:\Dev\Example\Project").matches(recorded));
    }

    #[test]
    fn posix_paths_stay_case_sensitive_and_exact() {
        let recorded = "/work/Project";
        for spelling in [
            "/work/Project",
            "/work/Project/",
            "/work/./Project",
            "/work/x/../Project",
            "//work/Project",
        ] {
            assert!(filter(spelling).matches(recorded), "{spelling}");
        }
        for spelling in ["/work/project", "/work", "/work/Project-extra", "/"] {
            assert!(!filter(spelling).matches(recorded), "{spelling}");
        }
        assert_eq!(key_of("/.."), "p|/");
    }

    #[test]
    fn git_bash_spelling_reads_both_ways() {
        let both = filter("/c/Dev/Example/Project");
        assert!(both.matches(r"C:\Dev\Example\Project"));
        assert!(both.matches("/c/Dev/Example/Project"));
        assert!(!both.matches("/c/dev/example/project"));
        assert!(filter("/c").matches(r"C:\"));
        assert_eq!(filter("/cc/x").keys.len(), 1);
        // The alias is a query reading only: a recorded Git Bash path stays literal.
        assert!(!filter(r"C:\Dev\Example\Project").matches("/c/Dev/Example/Project"));
    }

    #[test]
    fn unc_paths_match_with_either_separator_and_any_case() {
        let recorded = r"\\server\share\Project";
        for spelling in [
            r"\\server\share\Project",
            "//SERVER/share/project/",
            r"\\SERVER\\SHARE\Project\",
        ] {
            assert!(filter(spelling).matches(recorded), "{spelling}");
        }
        assert!(!filter(r"\\server\share\Other").matches(recorded));
        // `//server` alone is a POSIX path; `///x` is not a UNC root either.
        assert_eq!(filter("//server").keys, vec!["p|/server".to_string()]);
        assert_eq!(filter("///xy/z").keys, vec!["p|/xy/z".to_string()]);
        assert_eq!(filter("//ab/cd").keys.len(), 2);
        assert_eq!(filter("//a/b").keys.len(), 3);
    }

    #[test]
    fn windows_case_folding_covers_the_documented_alphabets() {
        for (upper, lower) in [
            ("\u{c9}t\u{e9}", "\u{e9}t\u{e9}"),
            ("\u{141}\u{f3}d\u{17a}", "\u{142}\u{f3}d\u{17a}"),
            ("\u{178}", "\u{ff}"),
            ("\u{139}\u{179}", "\u{13a}\u{17a}"),
            ("\u{391}\u{392}", "\u{3b1}\u{3b2}"),
            ("\u{416}\u{401}", "\u{436}\u{451}"),
            ("\u{130}", "\u{130}"),
        ] {
            assert_eq!(
                key_of(&format!(r"C:\{upper}")),
                key_of(&format!(r"c:\{lower}"))
            );
        }
        assert_ne!(key_of("/work/\u{c9}"), key_of("/work/\u{e9}"));
        assert_ne!(key_of(r"C:\\\u{d7}"), key_of(r"C:\\\u{f7}"));
        assert_eq!(fold_code_point('\u{3a2}'), '\u{3a2}');
        assert_eq!(fold_code_point('\u{138}'), '\u{138}');
        assert_eq!(fold_code_point('\u{d7}'), '\u{d7}');
    }

    #[test]
    fn relative_values_resolve_in_the_invoking_directorys_syntax() {
        let resolve = |value: &str, base: &str| {
            CwdFilter::parse(value, Some(base))
                .expect("readable path")
                .keys
        };
        assert_eq!(resolve(".", "/work/base"), vec!["p|/work/base"]);
        assert_eq!(
            resolve("a/../b/./c", "/work/base"),
            vec!["p|/work/base/b/c"]
        );
        assert_eq!(resolve("../../../..", "/work/base"), vec!["p|/"]);
        assert_eq!(resolve(r"a\b", "/work/base"), vec![r"p|/work/base/a\b"]);
        assert_eq!(resolve("child", r"C:\Dev\Me"), vec![r"w|c:\dev\me\child"]);
        assert_eq!(resolve(r"a\b/c", r"C:\Dev\Me"), vec![r"w|c:\dev\me\a\b\c"]);
        assert_eq!(resolve("..", r"D:\"), vec![r"w|d:\"]);
        assert_eq!(
            resolve("child", r"\\Server\Share\Dir"),
            vec![r"w|\\server\share\dir\child"]
        );
    }

    #[test]
    fn unreadable_values_are_loud_errors() {
        for value in [
            "",
            "   ",
            "C:",
            "C:project",
            r"\rooted",
            r"\\server",
            "/x\0y",
        ] {
            let error = CwdFilter::parse(value, Some("/work/base")).err();
            assert!(error.is_some(), "{value:?}");
        }
        for invoking in [None, Some(""), Some("relative"), Some("C:")] {
            assert!(CwdFilter::parse("child", invoking).is_err());
        }
        assert!(parse_args(&["needle".into(), "--cwd".into(), "C:".into()])
            .err()
            .is_some_and(|message| message.starts_with("--cwd:")));
    }

    #[test]
    fn recorded_directories_that_are_not_absolute_never_match() {
        let any = filter("/work/base");
        for recorded in ["", "   ", "relative/dir", "C:", r"\rooted"] {
            assert!(!any.matches(recorded), "{recorded:?}");
        }
    }

    /// Writes a transcript recording several directories; returns its folder.
    fn recorded_directories_folder(suffix: &str) -> PathBuf {
        let dir = tempdir_path(suffix);
        let transcript = dir.join("session.jsonl");
        let lines = [
            "not json \"cwd\"",
            "{\"type\":\"summary\"}",
            "{\"cwd\":7}",
            "{\"cwd\":\"/work/alpha\"}",
            "{\"message\":{\"cwd\":\"/work/nested\"}}",
            "{\"cwd\":\"/work/beta\"}",
        ];
        fs::write(&transcript, lines.join("\n")).expect("write transcript");
        dir
    }

    #[test]
    fn transcript_directory_check_reads_any_top_level_record() {
        let dir = recorded_directories_folder("cwd-any-record");
        let transcript = dir.join("session.jsonl");
        assert!(transcript_records_directory(
            &transcript,
            &filter("/work/alpha")
        ));
        assert!(transcript_records_directory(
            &transcript,
            &filter("/work/beta")
        ));
        assert!(!transcript_records_directory(
            &transcript,
            &filter("/work/nested")
        ));
        let absent = dir.join("absent.jsonl");
        assert!(!transcript_records_directory(
            &absent,
            &filter("/work/alpha")
        ));
        fs::remove_dir_all(&dir).ok();
    }

    fn discovered(path: &Path, session_id: &str, format: TranscriptFormat) -> DiscoveredFile {
        DiscoveredFile {
            path: path.to_path_buf(),
            slug: "slug".into(),
            session_id: session_id.into(),
            host_root: String::new(),
            format,
            session_title: None,
            session_created_at: None,
            session_updated_at: None,
        }
    }

    #[test]
    fn directory_selection_keeps_codex_files_and_checks_the_rest() {
        let dir = recorded_directories_folder("cwd-selection");
        let transcript = dir.join("session.jsonl");
        let never_read = dir.join("never-read.jsonl");
        let selected = |wanted: &str| -> Vec<String> {
            let candidates = vec![
                discovered(&transcript, "claude", TranscriptFormat::ClaudeCode),
                discovered(&transcript, "qwen", TranscriptFormat::QwenCode),
                discovered(&never_read, "codex", TranscriptFormat::Codex),
            ];
            select_by_recorded_directory(candidates, &filter(wanted))
                .into_iter()
                .map(|file| file.session_id)
                .collect()
        };
        assert_eq!(selected("/work/beta"), ["claude", "qwen", "codex"]);
        assert_eq!(selected("/work/nested"), ["codex"]);
        fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn parse_time_arg_relative_units() {
        let now = 1_000_000.0;
        // d / h / m / s suffixes.
        assert!((parse_time_arg("3d", now).unwrap() - (now - 3.0 * 86400.0)).abs() < 1e-9);
        assert!((parse_time_arg("2h", now).unwrap() - (now - 2.0 * 3600.0)).abs() < 1e-9);
        assert!((parse_time_arg("30m", now).unwrap() - (now - 30.0 * 60.0)).abs() < 1e-9);
        assert!((parse_time_arg("10s", now).unwrap() - (now - 10.0)).abs() < 1e-9);
        // Fractional value.
        assert!((parse_time_arg("0.5h", now).unwrap() - (now - 1800.0)).abs() < 1e-9);
    }

    #[test]
    fn parse_time_arg_iso8601() {
        // Absolute RFC3339 path.
        let v = parse_time_arg("2025-01-15T00:00:00Z", 0.0).unwrap();
        assert!(v > 1_700_000_000.0 && v < 1_900_000_000.0);
    }

    #[test]
    fn parse_time_arg_errors() {
        assert!(parse_time_arg("", 0.0).is_err());
        assert!(parse_time_arg("   ", 0.0).is_err());
        assert!(parse_time_arg("garbage", 0.0).is_err());
        // 'd' suffix with non-numeric head → falls through to ISO parse → err.
        assert!(parse_time_arg("xd", 0.0).is_err());
    }

    #[test]
    fn nudge_char_boundary_walks_forward() {
        // "héllo" — 'é' is two bytes, so index 2 isn't a char boundary.
        let s = "héllo";
        // Index 2 is mid-é; nudge to next boundary (3).
        assert_eq!(nudge_char_boundary(s, 2), 3);
        // 0 and len() are always boundaries.
        assert_eq!(nudge_char_boundary(s, 0), 0);
        assert_eq!(nudge_char_boundary(s, s.len()), s.len());
    }

    #[test]
    fn nudge_to_whitespace_no_op_at_endpoints() {
        // Covers line 347-348: cut at 0 or cut at end returns immediately.
        let text = "hello world";
        assert_eq!(nudge_to_whitespace(text, 0, -1, 20), 0);
        assert_eq!(nudge_to_whitespace(text, text.len(), 1, 20), text.len());
    }

    #[test]
    fn nudge_to_whitespace_walks_left() {
        // "hello world", cut at 7 (inside "world") → step left to whitespace
        // index 5 → return 5 + 1 = 6.
        let text = "hello world";
        assert_eq!(nudge_to_whitespace(text, 7, -1, 20), 6);
    }

    #[test]
    fn nudge_to_whitespace_walks_right() {
        let text = "hello world";
        // Cut at 3 (inside "hello"), step right to whitespace at 5.
        assert_eq!(nudge_to_whitespace(text, 3, 1, 20), 5);
    }

    #[test]
    fn nudge_to_whitespace_no_whitespace_in_range() {
        // No whitespace within max_nudge → returns original cut.
        let text = "aaaaaaaaaaaa";
        assert_eq!(nudge_to_whitespace(text, 5, -1, 20), 5);
        assert_eq!(nudge_to_whitespace(text, 5, 1, 20), 5);
    }

    #[test]
    fn make_snippet_centers_match() {
        let text = "alpha beta gamma delta epsilon zeta eta theta iota";
        // Match "gamma" at byte 11..16; snippet_chars=20 → ~10 chars each side.
        let mstart = text.find("gamma").unwrap();
        let mend = mstart + "gamma".len();
        let snippet = make_snippet(text, (mstart, mend), 20);
        assert!(snippet.contains("gamma"));
        assert!(snippet.len() <= 40); // ~snippet_chars + a little nudge slack
    }

    #[test]
    fn truncate_short_input_returns_as_is() {
        // Cover line 605: s.len() <= max returns the string verbatim.
        assert_eq!(truncate("short", 10), "short");
        assert_eq!(truncate("", 5), "");
    }

    #[test]
    fn truncate_long_input_appends_ellipsis() {
        // Covers lines 607-611: cut at max + ellipsis.
        let result = truncate("0123456789abcdef", 5);
        assert_eq!(result, "01234…");
    }

    #[test]
    fn truncate_walks_back_to_char_boundary() {
        // "héllo" — 'é' is bytes 1..3. max=2 lands mid-é; walk back to 1.
        let result = truncate("héllo world", 2);
        assert_eq!(result, "h…");
    }

    #[test]
    fn scan_file_open_error_returns_empty() {
        // Covers lines 212-214: File::open Err → return empty vec.
        let missing = PathBuf::from("/nonexistent/path/to/file.jsonl");
        let msgs = scan_file(&missing, TranscriptFormat::ClaudeCode, false, false, None);
        assert!(msgs.is_empty());
    }

    /// A user line whose `x` member nests `depth` containers, the innermost
    /// holding `inner`, so the whole line nests `depth + 1` levels.
    fn nested_line(content: &str, depth: usize, inner: &str) -> String {
        format!(
            r#"{{"message":{{"role":"user","content":"{content}"}},"x":{}{inner}{}}}"#,
            "[".repeat(depth),
            "]".repeat(depth)
        )
    }

    #[test]
    fn plain_parse_accepts_exactly_the_depths_value_accepts() {
        let marker = r#"{"$serde_json::private::Number":"7"}"#;
        for depth in MAXIMUM_PLAIN_DEPTH - 3..MAXIMUM_PLAIN_DEPTH + 2 {
            for inner in ["", "1", "{}", r#"{"a":1}"#, marker] {
                let line = nested_line("c", depth, inner);
                assert_eq!(
                    parse_plain(&line).is_ok(),
                    serde_json::from_str::<Value>(&line).is_ok(),
                    "depth {depth} inner {inner:?}"
                );
            }
        }
        // The boundary sits where the test expects it, not past both parsers.
        assert!(parse_plain(&nested_line("c", MAXIMUM_PLAIN_DEPTH - 1, "")).is_ok());
        assert!(parse_plain(&nested_line("c", MAXIMUM_PLAIN_DEPTH, "")).is_err());
    }

    #[test]
    fn scan_file_skips_lines_nested_past_the_limit_without_crashing() {
        // Unmarked and marked lines nested past serde_json's limit are
        // skipped (the unmarked one through the plain retry); the deepest
        // accepted marked line and an ordinary line are still read.
        let dir = tempdir_path("scan-deep");
        let path = dir.join("session.jsonl");
        let marker = r#"{"$serde_json::private::Number":"x"}"#;
        let lines = [
            nested_line("needle unmarked deep", 5_000, ""),
            nested_line("needle marked deep", MAXIMUM_PLAIN_DEPTH, marker),
            nested_line("needle marked limit", MAXIMUM_PLAIN_DEPTH - 2, marker),
            r#"{"message":{"role":"user","content":"needle shallow"}}"#.to_string(),
        ];
        fs::write(&path, lines.join("\n")).unwrap();
        let texts: Vec<_> = scan_file(&path, TranscriptFormat::ClaudeCode, false, false, None)
            .into_iter()
            .map(|message| (message.line_number, message.text_default))
            .collect();
        let _ = fs::remove_dir_all(&dir);
        assert_eq!(
            texts,
            [
                (3, "needle marked limit".to_string()),
                (4, "needle shallow".to_string())
            ]
        );
    }

    #[test]
    fn serde_private_member_names_read_as_plain_objects() {
        // With arbitrary_precision and raw_value, Value turns these objects
        // into a number, embedded JSON, or a parse error. Search reads them
        // as ordinary objects, as it did before those features: every
        // line is kept, and the object content of line 4 is no text rather
        // than the embedded string.
        let dir = tempdir_path("scan-serde-private");
        let path = dir.join("session.jsonl");
        let user = |content: &str, meta: &str| {
            format!(r#"{{"message":{{"role":"user","content":{content}}},"meta":{meta}}}"#)
        };
        let lines = [
            user(r#""needle plain""#, r#"{"note":"ordinary"}"#),
            user(
                r#""needle number""#,
                r#"{"$serde_json::private::Number":"nope"}"#,
            ),
            user(
                r#""needle raw""#,
                r#"[{"$serde_json::private::RawValue":"nope"}]"#,
            ),
            user(r#"{"$serde_json::private::RawValue":"\"spoofed\""}"#, "1"),
            user(
                r#""needle extra""#,
                r#"{"$serde_json::private::Number":"7","b":2}"#,
            ),
            user(
                r#""needle escaped""#,
                r#"{"\u0024serde_json::private::Number":"x"}"#,
            ),
        ];
        fs::write(&path, lines.join("\n")).unwrap();
        let texts: Vec<_> = scan_file(&path, TranscriptFormat::ClaudeCode, false, false, None)
            .into_iter()
            .map(|message| (message.line_number, message.text_default))
            .collect();
        let _ = fs::remove_dir_all(&dir);
        let expected = [
            (1, "needle plain"),
            (2, "needle number"),
            (3, "needle raw"),
            (4, ""),
            (5, "needle extra"),
            (6, "needle escaped"),
        ];
        let expected: Vec<_> = expected.map(|(line, text)| (line, text.to_string())).into();
        assert_eq!(texts, expected);
        // Nested arrays and objects stay plain; a duplicate key keeps the
        // last value in the first position, as Value does.
        let nested = r#"{"a":0,"b":[1,{"$serde_json::private::Number":"7"}],"a":2}"#;
        assert_eq!(
            parse_plain(nested).unwrap().to_string(),
            r#"{"a":2,"b":[1,{"$serde_json::private::Number":"7"}]}"#
        );
    }

    #[test]
    fn scan_file_skips_malformed_lines() {
        // Covers blank-line + bad-JSON + missing-message + missing-content
        // + empty-role + unparseable timestamp branches.
        let dir = tempdir_path("scan-skip");
        let path = dir.join("session.jsonl");
        let lines = [
            "",                                                                                 // blank
            "   ",                            // whitespace-only
            "{garbage",                       // bad JSON
            "{}",                             // no message
            r#"{"message":{}}"#,              // missing role
            r#"{"message":{"role":""}}"#,     // empty role
            r#"{"message":{"role":"user"}}"#, // no content
            r#"{"message":{"role":"user","content":""},"timestamp":"garbage"}"#, // bad ts
            r#"{"message":{"role":"user","content":"hi"},"timestamp":"2025-01-01T00:00:00Z"}"#, // good
        ];
        fs::write(&path, lines.join("\n")).unwrap();
        let msgs = scan_file(&path, TranscriptFormat::ClaudeCode, false, false, None);
        assert_eq!(msgs.len(), 2); // the empty-content user and the good user line
                                   // First valid message has content "" (line 7); second has "hi".
        assert_eq!(msgs.last().unwrap().text_default, "hi");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn codex_directory_entries_missing_path_is_empty() {
        assert!(codex_directory_entries(Path::new("/nonexistent/codex-root")).is_empty());
        assert!(read_codex_session_meta(Path::new("/nonexistent/codex-rollout")).is_none());
    }

    #[test]
    fn discover_files_prunes_old_mtimes_with_since() {
        // Covers lines 289-293: since-filter mtime branches.
        let root = tempdir_path("discover-prune");
        let slug = root.join("project-x");
        fs::create_dir_all(&slug).unwrap();
        fs::write(slug.join("sid-1.jsonl"), b"").unwrap();
        // Cutoff far in the future → entry is filtered out.
        let far_future = 1.0e12;
        let tagged = TranscriptRoot {
            path: root.clone(),
            format: TranscriptFormat::ClaudeCode,
            from_archive: false,
        };
        let files = discover_files(std::slice::from_ref(&tagged), Some(far_future), None);
        assert!(files.is_empty());
        // Without a cutoff, the file is discovered.
        let files2 = discover_files(std::slice::from_ref(&tagged), None, None);
        assert_eq!(files2.len(), 1);
        let _ = fs::remove_dir_all(&root);
    }

    /// mtime_pruned fallthrough: a pre-epoch mtime causes duration_since(UNIX_EPOCH)
    /// to fail, so the function returns false (err on inclusion).
    #[cfg(unix)]
    #[test]
    fn os_specific_mtime_pruned_deleted_entry_returns_false() {
        // Deleting the file after listing makes DirEntry::metadata() fail
        // (it stats lazily) -> the folded Err arm errs on inclusion.
        let root = tempdir_path("mtime-pruned-deleted");
        let file_path = root.join("gone.jsonl");
        fs::write(&file_path, b"").unwrap();
        let entry = std::fs::read_dir(&root)
            .expect("read_dir")
            .flatten()
            .next()
            .expect("one entry");
        fs::remove_file(&file_path).unwrap();
        assert!(!mtime_pruned(&entry, Some(f64::MAX)));
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn mtime_pruned_pre_epoch_mtime_returns_false() {
        use std::time::Duration;
        let root = tempdir_path("mtime-pruned-pre-epoch");
        let file_path = root.join("file.jsonl");
        fs::write(&file_path, b"").unwrap();

        let pre_epoch = SystemTime::UNIX_EPOCH
            .checked_sub(Duration::from_secs(86400))
            .expect("UNIX_EPOCH - 1 day overflows");
        if fs::File::open(&file_path)
            .ok()
            .and_then(|f| f.set_modified(pre_epoch).ok())
            .is_none()
        {
            eprintln!("skip: set_modified(pre-epoch) not supported on this filesystem");
            let _ = fs::remove_dir_all(&root);
            return;
        }

        let entry = std::fs::read_dir(&root)
            .expect("read_dir")
            .flatten()
            .next()
            .expect("one entry");

        let cutoff = 1_700_000_000.0;
        // duration_since(UNIX_EPOCH) fails for pre-epoch mtime, so mtime_pruned
        // must return false (include the file, don't prune it).
        assert!(
            !mtime_pruned(&entry, Some(cutoff)),
            "pre-epoch mtime should fall through to false (err on inclusion)"
        );
        let _ = fs::remove_dir_all(&root);
    }

    /// discover_files returns empty when the root directory is unreadable.
    #[cfg(unix)]
    #[test]
    fn os_specific_discover_files_unreadable_root_returns_empty() {
        use std::os::unix::fs::PermissionsExt;
        let root = tempdir_path("search-unreadable-root");
        fs::set_permissions(&root, fs::Permissions::from_mode(0o000)).unwrap();
        let tagged = TranscriptRoot {
            path: root.clone(),
            format: TranscriptFormat::ClaudeCode,
            from_archive: false,
        };
        let files = discover_files(std::slice::from_ref(&tagged), None, None);
        fs::set_permissions(&root, fs::Permissions::from_mode(0o755)).unwrap();
        let _ = fs::remove_dir_all(&root);
        assert!(files.is_empty(), "unreadable root should yield no files");
    }

    /// discover_files skips non-directory entries at the root level (i.e. a
    /// plain file directly under root, which passes the flatten but fails the
    /// is_dir check). No cfg(unix) needed: creating a plain file is portable.
    #[test]
    fn discover_files_non_dir_at_root_level_skipped() {
        let root = tempdir_path("search-nondirroot");
        // A plain file directly under root: the slug scan skips it.
        fs::write(root.join("not-a-slug.jsonl"), b"").unwrap();
        let tagged = TranscriptRoot {
            path: root.clone(),
            format: TranscriptFormat::ClaudeCode,
            from_archive: false,
        };
        let files = discover_files(std::slice::from_ref(&tagged), None, None);
        let _ = fs::remove_dir_all(&root);
        assert!(
            files.is_empty(),
            "a plain file at root level should be skipped"
        );
    }

    /// discover_files skips a slug directory that is unreadable.
    #[cfg(unix)]
    #[test]
    fn os_specific_discover_files_unreadable_slug_dir_skipped() {
        use std::os::unix::fs::PermissionsExt;
        let root = tempdir_path("search-unreadable-slug");
        let bad_slug = root.join("bad-slug");
        fs::create_dir_all(&bad_slug).unwrap();
        fs::write(bad_slug.join("session-x.jsonl"), b"").unwrap();
        fs::set_permissions(&bad_slug, fs::Permissions::from_mode(0o000)).unwrap();
        // chmod 000 does not block root (CI containers) or permissive
        // filesystems; the precondition is unobtainable there, so skip.
        if fs::read_dir(&bad_slug).is_ok() {
            fs::set_permissions(&bad_slug, fs::Permissions::from_mode(0o755)).unwrap();
            let _ = fs::remove_dir_all(&root);
            eprintln!("skipping: environment cannot produce an unreadable dir");
            return;
        }

        // Also set up a readable slug to confirm only the bad one is skipped.
        let good_slug = root.join("good-slug");
        fs::create_dir_all(&good_slug).unwrap();
        fs::write(good_slug.join("session-y.jsonl"), b"").unwrap();

        let tagged = TranscriptRoot {
            path: root.clone(),
            format: TranscriptFormat::ClaudeCode,
            from_archive: false,
        };
        let files = discover_files(std::slice::from_ref(&tagged), None, None);

        fs::set_permissions(&bad_slug, fs::Permissions::from_mode(0o755)).unwrap();
        let _ = fs::remove_dir_all(&root);

        // Only the good slug's file appears; the bad slug is silently skipped.
        assert_eq!(files.len(), 1, "expected only the good slug's file");
        assert!(
            files[0].slug == "good-slug",
            "wrong slug: {}",
            files[0].slug
        );
    }

    /// discover_files skips a dangling symlink inside a slug directory: its
    /// file_type() returns the symlink type (not is_file/is_dir), which is
    /// neither branch, and the entry is skipped.
    #[cfg(unix)]
    #[test]
    fn os_specific_discover_files_dangling_symlink_in_slug_skipped() {
        use std::os::unix::fs::symlink;
        let root = tempdir_path("search-dangling-symlink");
        let slug = root.join("slug-b");
        fs::create_dir_all(&slug).unwrap();
        // Dangling symlink: target does not exist.
        symlink("/nonexistent/ghost.jsonl", slug.join("ghost.jsonl")).unwrap();

        let tagged = TranscriptRoot {
            path: root.clone(),
            format: TranscriptFormat::ClaudeCode,
            from_archive: false,
        };
        let files = discover_files(std::slice::from_ref(&tagged), None, None);
        let _ = fs::remove_dir_all(&root);

        assert!(
            files.is_empty(),
            "dangling symlink should be skipped, got {} files",
            files.len()
        );
    }

    /// contains_ascii_ci break branch: fires when the pattern's first byte is
    /// non-alphabetic (b0 == b0_upper) and the only occurrence of that byte in
    /// the haystack is at an index > last_start (too close to the end for the
    /// pattern to fit). The break exits the iterator and returns false.
    #[test]
    fn contains_ascii_ci_break_when_first_byte_only_at_tail() {
        // Pattern "1ab": first byte is b'1' (non-alphabetic: b0 == b0_upper).
        // Haystack "xx1": the only '1' is at index 2, but last_start = 0
        // (haystack.len() 3 - pattern.len() 3 = 0), so i=2 > last_start=0
        // triggers the break and the function returns false.
        assert!(
            !contains_ascii_ci(b"xx1", b"1ab"),
            "candidate at index > last_start should break and return false"
        );

        // Sanity: the pattern IS found when there is enough room.
        assert!(
            contains_ascii_ci(b"1ab", b"1ab"),
            "should find pattern at index 0"
        );
    }

    #[test]
    fn parse_search_args_collects_archive_roots() {
        let parsed = parse_args(&[
            "needle".to_string(),
            "--archive-root".to_string(),
            "/path/to/archive".to_string(),
        ])
        .unwrap();
        assert_eq!(
            parsed.archive_roots,
            vec![PathBuf::from("/path/to/archive")]
        );
        assert!(parse_args(&["needle".to_string(), "--archive-root".to_string()]).is_err());
    }

    #[test]
    fn jsonl_serialization_escapes_non_ascii_for_windows_stdout() {
        let record = json!({"text": "ASCII café 😀", "count": 1});
        assert_eq!(
            json_line(&record),
            r#"{"text":"ASCII caf\u00e9 \ud83d\ude00","count":1}"#
        );
    }

    #[test]
    fn kimi_timestamp_normalization_handles_numbers_strings_and_invalid() {
        assert_eq!(
            parse_kimi_event_time(Some(&json!(1778414400123_i64))),
            (
                Some(1778414400.123),
                "2026-05-10T12:00:00.123Z".to_string()
            )
        );
        assert_eq!(
            parse_kimi_event_time(Some(&json!(1736899200000.0))),
            (
                Some(1736899200.0),
                "2025-01-15T00:00:00.000Z".to_string()
            )
        );
        assert_eq!(parse_kimi_event_time(Some(&json!(-5))), (None, String::new()));
        assert_eq!(parse_kimi_event_time(Some(&json!(-5.5))), (None, String::new()));
        assert_eq!(
            parse_kimi_event_time(Some(&json!(MAX_EPOCH_MS + 1))),
            (None, String::new())
        );
        assert_eq!(
            parse_kimi_event_time(Some(&json!("1778414400000"))),
            (None, String::new())
        );
        assert_eq!(
            parse_kimi_state_timestamp(Some(&json!("2026-05-09T14:00:00+02:00"))),
            Some("2026-05-09T12:00:00.000Z".to_string())
        );
        assert_eq!(
            parse_kimi_state_timestamp(Some(&json!("1969-12-31T23:59:59Z"))),
            None
        );
        assert_eq!(
            parse_kimi_state_timestamp(Some(&json!("not-a-timestamp"))),
            None
        );
        assert_eq!(parse_kimi_state_timestamp(Some(&json!(true))), None);
        assert!(!path_mtime_pruned(Path::new("/nonexistent-kimi-path-xyz"), Some(1.0)));

        let path = std::env::temp_dir().join(format!("walker-kimi-preepoch-{}", std::process::id()));
        let file = std::fs::File::create(&path).unwrap();
        file.set_times(
            std::fs::FileTimes::new().set_modified(UNIX_EPOCH - std::time::Duration::from_secs(1)),
        )
        .unwrap();
        assert!(!path_mtime_pruned(&path, Some(1.0)));
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn kimi_discovery_dedups_canonical_wire_and_handles_bad_state() {
        let tmp = std::env::temp_dir().join(format!(
            "walker-kimi-unit-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&tmp);
        let session_dir = tmp.join("sessions/wd_a/session_s1");
        let agent_dir = session_dir.join("agents/main");
        std::fs::create_dir_all(&agent_dir).unwrap();
        std::fs::create_dir_all(session_dir.join("agents/empty_agent")).unwrap();
        std::fs::write(session_dir.join("agents/stray.txt"), "x").unwrap();
        std::fs::write(tmp.join("sessions/stray.txt"), "x").unwrap();
        std::fs::write(tmp.join("sessions/wd_a/stray.txt"), "x").unwrap();
        std::fs::create_dir_all(tmp.join("sessions/wd_a/other_dir")).unwrap();
        std::fs::write(session_dir.join("state.json"), "{broken").unwrap();
        std::fs::write(agent_dir.join("wire.jsonl"), "{}\n").unwrap();
        let index_line = json!({
            "sessionId": "idx-s1",
            "sessionDir": session_dir.to_string_lossy(),
            "workDir": "/work/a"
        });
        std::fs::write(
            tmp.join("session_index.jsonl"),
            format!("\n{index_line}\n{index_line}\n{{\"sessionId\":\"no-dir\"}}\n"),
        )
        .unwrap();
        let root = TranscriptRoot {
            path: tmp.clone(),
            format: TranscriptFormat::KimiCode,
            from_archive: false,
        };
        let mut seen = HashSet::new();
        let mut files = Vec::new();
        discover_kimi_files(&root, None, None, &mut seen, &mut files);
        assert_eq!(files.len(), 1);
        assert_eq!(files[0].session_id, "idx-s1");
        assert_eq!(files[0].slug, "/work/a");
        assert!(files[0].session_title.is_none());
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn literal_prefilter_passes_files_that_escape_a_pattern_character() {
        // (pattern, case sensitive, raw file bytes, passes the filter)
        let cases = [
            ("src/main", false, r"src\/main", true),
            ("srcmain", false, r"src\/main", false),
            ("a<b", false, r"a\u003cb", true),
            ("a<b", true, r"a\u003Cb", true),
            ("zebra", false, r"\u005Aebra", true),
            ("zebra", true, r"\u005Aebra", false),
            ("quokka", false, r"\u003c \u00e9 \uzzzz \u12", false),
            ("kelvin", false, r"\u212Aelvin", true),
            ("sun", false, r"\u017Fun", true),
            ("kelvin", true, r"\u212aelvin", false),
            ("quad", false, r"\u212a \u017f", false),
        ];
        for (pattern, case_sensitive, raw, passes) in cases {
            let mut words = vec![pattern.to_string()];
            if case_sensitive {
                words.push("--case-sensitive".to_string());
            }
            let args = parse_args(&words).expect("valid arguments");
            let prefilter = PreFilter::build(&args).expect("plain literal");
            assert_eq!(
                prefilter.contains(raw.as_bytes()),
                passes,
                "{pattern} in {raw}"
            );
        }
    }

    #[test]
    fn literal_prefilter_is_off_for_punctuation_under_tool_blocks() {
        let build = |words: &[&str]| {
            let words: Vec<String> = words.iter().map(|word| word.to_string()).collect();
            PreFilter::build(&parse_args(&words).expect("valid arguments"))
        };
        assert!(build(&["[7,8]", "--include-tool-blocks"]).is_none());
        assert!(build(&["[7,8]"]).is_some());
        assert!(build(&["seven", "--include-tool-blocks"]).is_some());
    }
}
