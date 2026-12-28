// Beacon-mode subcommands: beacons-latest and beacons-history.
// See ../SPEC.md "Subcommands" for the contract.

use rayon::prelude::*;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs::File;
use std::io::{BufRead, Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::Instant;

use crate::content::{extract_text, user_content_is_tool_result};
use crate::{current_unix, parse_iso8601, walker_roots};

#[derive(Deserialize)]
struct Entry {
    #[serde(rename = "type")]
    entry_type: Option<String>,
    timestamp: Option<String>,
    message: Option<Message>,
}

#[derive(Deserialize)]
struct Message {
    role: Option<String>,
    /// Untyped because real-world transcripts use either a Vec of content
    /// blocks OR a bare string for the user role. A strictly-typed Vec<...>
    /// silently skips the bare-string variants and miscounts user events.
    content: Option<Value>,
}

#[derive(Serialize, Clone, Debug)]
struct Beacon {
    kind: String,
    eta_seconds: f64,
    summary: String,
    /// Optional per SPEC: parses when absent, passed through when present, and
    /// omitted from beacons-latest output when the source beacon lacked it.
    #[serde(skip_serializing_if = "Option::is_none")]
    drift: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    beats_left: Option<i64>,
}

/// Deserialization shape: `eta_seconds` lands as an Option so `parse_beacon`
/// can apply the kind-aware rule — required for begin/report, optional for
/// end (defaults to 0). Agents routinely omit `eta_seconds` on end beacons,
/// and rejecting those left lifecycles permanently open. SPEC beacons-latest.
#[derive(Deserialize)]
struct RawBeacon {
    kind: String,
    #[serde(default)]
    eta_seconds: Option<f64>,
    summary: String,
    #[serde(default)]
    drift: Option<String>,
    #[serde(default)]
    beats_left: Option<i64>,
}

fn parse_beacon(body: &str) -> Option<Beacon> {
    let raw: RawBeacon = serde_json::from_str(body).ok()?;
    let eta_seconds = match raw.eta_seconds {
        Some(v) => v,
        None if raw.kind == "end" => 0.0,
        None => return None,
    };
    Some(Beacon {
        kind: raw.kind,
        eta_seconds,
        summary: raw.summary,
        drift: raw.drift,
        beats_left: raw.beats_left,
    })
}

fn beacon_re() -> Regex {
    // (?s) makes `.` match newlines so a multi-line JSON body works.
    // Non-greedy {.*?} so two beacons in one text don't merge.
    Regex::new(r"(?s)<progress-beacon>\s*(\{.*?\})\s*</progress-beacon>")
        .expect("static regex compiles")
}

const TAIL_CHUNK_SIZE: usize = 64 * 1024;

/// Decode one JSONL line for `beacons-latest`: return the last well-formed
/// beacon in an assistant entry along with its parsed timestamp.
fn parse_latest_line(raw: &str, re: &Regex) -> Option<(Beacon, f64)> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let entry: Entry = serde_json::from_str(trimmed).ok()?;
    let msg = entry.message?;
    if msg.role.as_deref() != Some("assistant") {
        return None;
    }
    let content = msg.content?;
    let ts_str = entry.timestamp.filter(|s| !s.is_empty())?;
    let ts = parse_iso8601(&ts_str)?;
    let combined = extract_text(&content, false);
    let mut entry_beacon: Option<Beacon> = None;
    for caps in re.captures_iter(&combined) {
        if let Some(b) = parse_beacon(&caps[1]) {
            entry_beacon = Some(b);
        }
    }
    entry_beacon.map(|b| (b, ts))
}

/// Walk one transcript file. For each assistant entry, parse the latest
/// well-formed beacon embedded in its text content. Return the (beacon,
/// entry-timestamp) pair from the entry with the highest timestamp.
fn find_latest_in_path(path: &Path, re: &Regex) -> Option<(Beacon, f64)> {
    let mut reader = crate::archive::open_transcript(path)?;
    let mut latest: Option<(Beacon, f64)> = None;
    // Reused line buffer; see walk_group in main.rs for the rationale.
    let mut line = String::with_capacity(8 * 1024);
    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) => break,
            Ok(_) => {}
            Err(_) => continue,
        }
        if let Some((b, ts)) = parse_latest_line(&line, re) {
            if latest.as_ref().is_none_or(|(_, t)| ts >= *t) {
                latest = Some((b, ts));
            }
        }
    }
    latest
}

fn try_parse_latest_bytes(raw: &[u8], re: &Regex) -> Option<(Beacon, f64)> {
    std::str::from_utf8(raw)
        .ok()
        .and_then(|s| parse_latest_line(s, re))
}

fn assemble_tail_line(suffix: &[u8], fragments: &[Vec<u8>]) -> Vec<u8> {
    let total_len = suffix.len() + fragments.iter().map(Vec::len).sum::<usize>();
    let mut line = Vec::with_capacity(total_len);
    line.extend_from_slice(suffix);
    for fragment in fragments.iter().rev() {
        line.extend_from_slice(fragment);
    }
    line
}

/// Read a plain transcript backwards from EOF in `chunk_size`-byte blocks and
/// return the first valid beacon-bearing assistant entry encountered.
fn find_latest_from_tail_reader<R: Read + Seek>(
    reader: &mut R,
    file_len: u64,
    chunk_size: usize,
    re: &Regex,
) -> Option<(Beacon, f64)> {
    if file_len == 0 {
        return None;
    }
    let mut pos = file_len;
    let mut buf = vec![0u8; chunk_size];
    let mut fragments: Vec<Vec<u8>> = Vec::new();

    while pos > 0 {
        let read_len = std::cmp::min(pos, chunk_size as u64) as usize;
        pos -= read_len as u64;
        reader.seek(SeekFrom::Start(pos)).ok()?;
        reader.read_exact(&mut buf[..read_len]).ok()?;
        let slice = &buf[..read_len];

        match slice.iter().rposition(|&b| b == b'\n') {
            None => fragments.push(slice.to_vec()),
            Some(mut nl) => {
                let assembled = assemble_tail_line(&slice[nl + 1..], &fragments);
                fragments.clear();
                if let Some(hit) = try_parse_latest_bytes(&assembled, re) {
                    return Some(hit);
                }
                while let Some(prev_nl) = slice[..nl].iter().rposition(|&b| b == b'\n') {
                    if let Some(hit) = try_parse_latest_bytes(&slice[prev_nl + 1..nl], re) {
                        return Some(hit);
                    }
                    nl = prev_nl;
                }
                fragments.push(slice[..nl].to_vec());
            }
        }
    }

    if !fragments.is_empty() {
        let assembled = assemble_tail_line(&[], &fragments);
        return try_parse_latest_bytes(&assembled, re);
    }
    None
}

fn find_latest_from_tail(path: &Path, chunk_size: usize, re: &Regex) -> Option<(Beacon, f64)> {
    let mut file = File::open(path).ok()?;
    let file_len = file.metadata().ok()?.len();
    find_latest_from_tail_reader(&mut file, file_len, chunk_size, re)
}

struct SessionEvents {
    beacons: Vec<(Beacon, f64)>,
    /// Sorted ascending by timestamp. `bool` is true for user-type entries,
    /// false for assistant-type entries. Used to detect agent-waiting-on-user
    /// idle gaps for bias-factor correction.
    events: Vec<(f64, bool)>,
}

/// Walk one transcript file and collect both beacons (with entry timestamps)
/// and the timestamp + user/assistant flag for every entry. The event list
/// powers idle-gap detection in beacons-history.
fn collect_session_events_in_path(path: &Path, re: &Regex) -> SessionEvents {
    let mut beacons: Vec<(Beacon, f64)> = Vec::new();
    let mut events: Vec<(f64, bool)> = Vec::new();
    let mut reader = match crate::archive::open_transcript(path) {
        Some(r) => r,
        None => return SessionEvents { beacons, events },
    };
    // Reused line buffer; see walk_group in main.rs for the rationale.
    let mut buf = String::with_capacity(8 * 1024);
    loop {
        buf.clear();
        match reader.read_line(&mut buf) {
            Ok(0) => break,
            Ok(_) => {}
            Err(_) => continue,
        }
        let line = buf.trim();
        if line.is_empty() {
            continue;
        }
        let entry: Entry = match serde_json::from_str(line) {
            Ok(e) => e,
            Err(_) => continue,
        };
        let ts_str = match &entry.timestamp {
            Some(s) if !s.is_empty() => s.clone(),
            _ => continue,
        };
        let ts = match parse_iso8601(&ts_str) {
            Some(t) => t,
            None => continue,
        };
        let is_user_entry = entry.entry_type.as_deref() == Some("user");
        if is_user_entry {
            // Distinguish real user prompts (text or bare string) from
            // tool_result entries (which the JSONL also tags as `type: user`).
            // Tool results are agent-active time; only real prompts mark idle.
            let content_ref = entry.message.as_ref().and_then(|m| m.content.as_ref());
            let is_real_user = !user_content_is_tool_result(content_ref);
            events.push((ts, is_real_user));
            continue;
        }
        let msg = match entry.message {
            Some(m) => m,
            None => continue,
        };
        if msg.role.as_deref() != Some("assistant") {
            continue;
        }
        let content = match msg.content {
            Some(c) => c,
            None => continue,
        };
        events.push((ts, false));
        let combined = extract_text(&content, false);
        for caps in re.captures_iter(&combined) {
            // Group 1 is non-optional in the beacon regex, so index directly.
            if let Some(b) = parse_beacon(&caps[1]) {
                beacons.push((b, ts));
            }
        }
    }
    events.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap());
    SessionEvents { beacons, events }
}

/// Sum the portion of [lo, hi] occupied by gaps that precede a user entry.
/// A gap "precedes a user entry" when events[i] is user-type and the gap is
/// computed from events[i-1].timestamp to events[i].timestamp. Gaps are
/// clipped to [lo, hi] so events outside the begin/end window don't leak in.
fn compute_idle_in_window(events: &[(f64, bool)], lo: f64, hi: f64) -> f64 {
    if events.len() < 2 {
        return 0.0;
    }
    let mut idle = 0.0;
    for i in 1..events.len() {
        let (prev_ts, _) = events[i - 1];
        let (ts, is_user) = events[i];
        if !is_user {
            continue;
        }
        let gap_lo = prev_ts.max(lo);
        let gap_hi = ts.min(hi);
        if gap_hi > gap_lo {
            idle += gap_hi - gap_lo;
        }
    }
    idle
}

struct LatestArgs {
    session_id: String,
    projects_root: Option<PathBuf>,
    extra_projects_roots: Vec<PathBuf>,
    archive_roots: Vec<PathBuf>,
    read_config: bool,
    now_unix: Option<f64>,
}

fn parse_latest_args(args: &[String]) -> Result<LatestArgs, String> {
    let mut session_id: Option<String> = None;
    let mut projects_root: Option<PathBuf> = None;
    let mut extra_projects_roots: Vec<PathBuf> = Vec::new();
    let mut archive_roots: Vec<PathBuf> = Vec::new();
    let mut read_config = true;
    let mut now_unix: Option<f64> = None;
    let mut iter = args.iter();
    while let Some(flag) = iter.next() {
        match flag.as_str() {
            "--session-id" => {
                session_id = Some(iter.next().ok_or("--session-id needs a value")?.clone());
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
                now_unix = Some(
                    iter.next()
                        .ok_or("--now needs a value")?
                        .parse()
                        .map_err(|e| format!("--now: {e}"))?,
                );
            }
            _ => return Err(format!("unknown flag: {flag}")),
        }
    }
    let session_id = session_id.ok_or("--session-id is required")?;
    Ok(LatestArgs {
        session_id,
        projects_root,
        extra_projects_roots,
        archive_roots,
        read_config,
        now_unix,
    })
}

/// Locate the transcript(s) for a single session id by walking the directory
/// tree directly, rather than compiling and matching two `glob` patterns.
/// Mirrors the glob semantics it replaces:
///   parent:   <root>/*/<session_id>.jsonl
///   subagent: <root>/*/*/subagents/agent-<session_id>.jsonl
/// For the parent form this probes one file per slug dir (a single stat)
/// instead of listing every slug dir's contents the way `glob` does, which is
/// the bulk of the win on a large fleet.
///
/// Every probe is a filesystem round trip, which dominates on a network
/// share, so roots, slug dirs and session dirs are probed in parallel.
/// rayon's indexed `collect` keeps the result in the sequential walk order
/// (root, then slug, parents before that slug's subagents), so the caller's
/// tie-breaking reduction sees exactly the order a serial walk produces.
fn discover_latest_paths(
    roots: &[crate::walker_roots::ResolvedRoot],
    session_id: &str,
) -> Vec<PathBuf> {
    let names = LatestNames {
        parents: [
            format!("{session_id}.jsonl"),
            format!("{session_id}.jsonl.zst"),
        ],
        subagents: [
            format!("agent-{session_id}.jsonl"),
            format!("agent-{session_id}.jsonl.zst"),
        ],
    };
    let per_root: Vec<Vec<PathBuf>> = roots
        .par_iter()
        .map(|root| latest_paths_in_root(&root.path, &names))
        .collect();
    per_root.into_iter().flatten().collect()
}

/// File names that can hold one session id's transcript.
struct LatestNames {
    parents: [String; 2],
    subagents: [String; 2],
}

/// Subdirectories of `dir`, in listing order; `None` when `dir` is unreadable.
fn child_dirs(dir: &Path) -> Option<Vec<PathBuf>> {
    let entries = std::fs::read_dir(dir).ok()?;
    Some(
        entries
            .flatten()
            .filter(|entry| entry.file_type().map(|kind| kind.is_dir()).unwrap_or(false))
            .map(|entry| entry.path())
            .collect(),
    )
}

fn latest_paths_in_root(root: &Path, names: &LatestNames) -> Vec<PathBuf> {
    let slugs = child_dirs(root).unwrap_or_default();
    let per_slug: Vec<Vec<PathBuf>> = slugs
        .par_iter()
        .map(|slug| latest_paths_in_slug(slug, names))
        .collect();
    per_slug.into_iter().flatten().collect()
}

fn latest_paths_in_slug(slug: &Path, names: &LatestNames) -> Vec<PathBuf> {
    let mut paths: Vec<PathBuf> = names
        .parents
        .iter()
        .map(|name| slug.join(name))
        .filter(|parent| parent.is_file())
        .collect();
    let sessions = match child_dirs(slug) {
        Some(sessions) => sessions,
        None => return paths,
    };
    let per_session: Vec<Vec<PathBuf>> = sessions
        .par_iter()
        .map(|session| {
            let subagents = session.join("subagents");
            names
                .subagents
                .iter()
                .map(|name| subagents.join(name))
                .filter(|subagent| subagent.is_file())
                .collect()
        })
        .collect();
    paths.extend(per_session.into_iter().flatten());
    paths
}

/// Fast-path probe: enumerate each root's immediate project directories once and
/// stat `<slug>/<session_id>.jsonl` without listing slug subdirectories or
/// probing `.jsonl.zst`. Returns `Some(path)` only when there is exactly one
/// matching plain parent across all effective roots and it lives in a non-archive
/// root. Any ambiguity, unreadable root, or archive-only match returns `None` so
/// the caller falls back to full discovery.
fn find_unique_live_plain_parent(
    roots: &[crate::walker_roots::ResolvedRoot],
    session_id: &str,
) -> Option<PathBuf> {
    let parent_name = format!("{session_id}.jsonl");
    let mut matched: Option<(PathBuf, bool)> = None;
    for root in roots {
        let slug_entries = std::fs::read_dir(&root.path).ok()?;
        for slug in slug_entries {
            let slug = slug.ok()?;
            if !slug.file_type().ok()?.is_dir() {
                continue;
            }
            let candidate = slug.path().join(&parent_name);
            match std::fs::metadata(&candidate) {
                Ok(metadata) if metadata.is_file() => {
                    if matched.is_some() {
                        return None;
                    }
                    matched = Some((candidate, root.from_archive));
                }
                Ok(_) => {}
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                Err(_) => return None,
            }
        }
    }
    match matched {
        Some((path, false)) => Some(path),
        _ => None,
    }
}

fn read_unique_live_parent_tail<F>(
    roots: &[crate::walker_roots::ResolvedRoot],
    session_id: &str,
    mut read_tail: F,
) -> Option<(Beacon, f64)>
where
    F: FnMut(&Path) -> Option<(Beacon, f64)>,
{
    let parent_path = find_unique_live_plain_parent(roots, session_id)?;
    read_tail(&parent_path)
}

fn resolve_latest(
    roots: &[crate::walker_roots::ResolvedRoot],
    session_id: &str,
    re: &Regex,
) -> Option<(Beacon, f64)> {
    if let Some(hit) = read_unique_live_parent_tail(roots, session_id, |path| {
        find_latest_from_tail(path, TAIL_CHUNK_SIZE, re)
    }) {
        return Some(hit);
    }
    find_latest_in_roots(roots, session_id)
}

fn find_latest_in_roots(
    roots: &[walker_roots::ResolvedRoot],
    session_id: &str,
) -> Option<(Beacon, f64)> {
    let paths = discover_latest_paths(roots, session_id);
    let re = beacon_re();
    let per_path: Vec<Option<(Beacon, f64)>> = paths
        .par_iter()
        .map(|p| find_latest_in_path(p, &re))
        .collect();
    per_path
        .into_iter()
        .flatten()
        .max_by(|(_, a), (_, b)| a.partial_cmp(b).unwrap())
}

pub fn run_latest(args: &[String]) {
    #[expect(
        clippy::disallowed_methods,
        reason = "feeds only the elapsed_ms output field the harness strips"
    )]
    let started = Instant::now();
    let parsed = match parse_latest_args(args) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("walker: beacons-latest: {e}");
            std::process::exit(2);
        }
    };
    let roots = walker_roots::resolve_roots(
        parsed.projects_root.clone(),
        &parsed.extra_projects_roots,
        &parsed.archive_roots,
        parsed.read_config,
    );
    let now_unix = parsed.now_unix.unwrap_or_else(current_unix);

    let re = beacon_re();
    let result = resolve_latest(&roots, &parsed.session_id, &re);

    let elapsed_ms = started.elapsed().as_millis() as u64;
    let (beacon_v, emitted_at, age_seconds) = match result {
        Some((b, t)) => {
            let v = serde_json::to_value(&b).unwrap_or(Value::Null);
            (v, Some(t), Some(now_unix - t))
        }
        None => (Value::Null, None, None),
    };
    let out = json!({
        "beacon": beacon_v,
        "emitted_at": emitted_at,
        "age_seconds": age_seconds,
        "elapsed_ms": elapsed_ms,
    });
    crate::print_line(out);
}

struct HistoryArgs {
    period_seconds: u64,
    win_start_unix: f64,
    projects_root: Option<PathBuf>,
    extra_projects_roots: Vec<PathBuf>,
    archive_roots: Vec<PathBuf>,
    read_config: bool,
    now_unix: Option<f64>,
}

fn parse_history_args(args: &[String]) -> Result<HistoryArgs, String> {
    let mut period_seconds: Option<u64> = None;
    let mut win_start_unix: Option<f64> = None;
    let mut projects_root: Option<PathBuf> = None;
    let mut extra_projects_roots: Vec<PathBuf> = Vec::new();
    let mut archive_roots: Vec<PathBuf> = Vec::new();
    let mut read_config = true;
    let mut now_unix: Option<f64> = None;
    let mut iter = args.iter();
    while let Some(flag) = iter.next() {
        match flag.as_str() {
            "--period" => {
                period_seconds = Some(
                    iter.next()
                        .ok_or("--period needs a value")?
                        .parse()
                        .map_err(|e| format!("--period: {e}"))?,
                );
            }
            "--win-start" => {
                win_start_unix = Some(
                    iter.next()
                        .ok_or("--win-start needs a value")?
                        .parse()
                        .map_err(|e| format!("--win-start: {e}"))?,
                );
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
                now_unix = Some(
                    iter.next()
                        .ok_or("--now needs a value")?
                        .parse()
                        .map_err(|e| format!("--now: {e}"))?,
                );
            }
            _ => return Err(format!("unknown flag: {flag}")),
        }
    }
    Ok(HistoryArgs {
        period_seconds: period_seconds.ok_or("--period is required")?,
        win_start_unix: win_start_unix.unwrap_or(0.0),
        projects_root,
        extra_projects_roots,
        archive_roots,
        read_config,
        now_unix,
    })
}

fn bias_factor(pairs: &[(f64, f64)]) -> Option<f64> {
    if pairs.is_empty() {
        return None;
    }
    let mut ratios: Vec<f64> = pairs
        .iter()
        .filter(|(eta, _)| *eta > 0.0)
        .map(|(eta, actual)| actual / eta)
        .collect();
    if ratios.is_empty() {
        return None;
    }
    ratios.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let n = ratios.len();
    Some(if n % 2 == 1 {
        ratios[n / 2]
    } else {
        (ratios[n / 2 - 1] + ratios[n / 2]) / 2.0
    })
}

pub fn run_history(args: &[String]) {
    #[expect(
        clippy::disallowed_methods,
        reason = "feeds only the elapsed_ms output field the harness strips"
    )]
    let started = Instant::now();
    let parsed = match parse_history_args(args) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("walker: beacons-history: {e}");
            std::process::exit(2);
        }
    };
    let now_unix = parsed.now_unix.unwrap_or_else(current_unix);
    let period_cutoff = now_unix - parsed.period_seconds as f64;
    // Beacons before window_lo are dropped; pairing runs on the survivors, so
    // a pair requires its begin (and end) timestamp inside the window.
    let window_lo = period_cutoff.max(parsed.win_start_unix);
    let roots = walker_roots::resolve_roots(
        parsed.projects_root.clone(),
        &parsed.extra_projects_roots,
        &parsed.archive_roots,
        parsed.read_config,
    );

    // Same discovery as cost/events, with the mtime prune disabled: history
    // pairing must see every transcript regardless of age.
    let pool = crate::walk_pool();
    // Discovery runs inside the walk pool so its parallel slug scan does not
    // start rayon's global pool as a second pool on every spawn.
    let groups =
        pool.install(|| crate::transcript::discover_groups(&roots, f64::NEG_INFINITY, false));
    let session_count = groups.len();
    let re = beacon_re();

    // Flatten group paths into an indexable list so rayon can fan out one task
    // per group. Group identity (slug, sid) no longer matters past this point —
    // pair output is keyed by (eta, active) and conformance sorts pairs before
    // comparing. Mirrors the cost-mode and cpp parallel patterns.
    let group_paths: Vec<Vec<PathBuf>> = groups.into_values().collect();

    // Pairs feed bias_factor as (begin_eta, active_elapsed). pair_meta carries
    // the (wall, idle, active) breakdown for the JSON output, parallel-indexed.
    // regex::Regex is Send+Sync for read-only matching, so the shared `re`
    // works across workers. Each task gets local beacons/events buffers; final
    // pair tuples are concatenated via reduce.
    // Aliases keep the binding readable (clippy::type_complexity).
    type BiasPairs = Vec<(f64, f64)>; // (begin_eta, active_elapsed)
    type PairMeta = Vec<(f64, f64, f64)>; // (wall, idle, active)
    let (pairs, pair_meta): (BiasPairs, PairMeta) = pool.install(|| {
        group_paths
            .par_iter()
            .map(|paths| {
                let mut beacons_all: Vec<(Beacon, f64)> = Vec::new();
                let mut events_all: Vec<(f64, bool)> = Vec::new();
                for path in paths {
                    let se = collect_session_events_in_path(path, &re);
                    beacons_all.extend(se.beacons);
                    events_all.extend(se.events);
                }
                events_all.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap());
                // Drop beacons before the window, then iterate in timestamp
                // order tracking a single in-flight pending_begin: one pair per
                // properly-closed begin->end lifecycle. Stable sort keeps file
                // order on ties for cross-impl determinism.
                beacons_all.retain(|(_, ts)| *ts >= window_lo);
                beacons_all.sort_by(|a, b| a.1.partial_cmp(&b.1).unwrap());

                let mut local_pairs: Vec<(f64, f64)> = Vec::new();
                let mut local_meta: Vec<(f64, f64, f64)> = Vec::new();
                let mut pending_begin: Option<(f64, f64)> = None; // (begin_ts, begin_eta)
                for (b, ts) in &beacons_all {
                    match b.kind.as_str() {
                        "begin" => pending_begin = Some((*ts, b.eta_seconds)),
                        "end" => {
                            if let Some((begin_ts, begin_eta)) = pending_begin {
                                if *ts > begin_ts {
                                    let wall = *ts - begin_ts;
                                    let idle = compute_idle_in_window(&events_all, begin_ts, *ts);
                                    let active = (wall - idle).max(0.0);
                                    local_pairs.push((begin_eta, active));
                                    local_meta.push((wall, idle, active));
                                    pending_begin = None;
                                }
                            }
                        }
                        _ => {}
                    }
                }
                (local_pairs, local_meta)
            })
            .reduce(
                || (Vec::new(), Vec::new()),
                |(mut ap, mut am), (mut bp, mut bm)| {
                    ap.append(&mut bp);
                    am.append(&mut bm);
                    (ap, am)
                },
            )
    });

    let bias = bias_factor(&pairs);
    let elapsed_ms = started.elapsed().as_millis() as u64;
    let pair_objs: Vec<Value> = pairs
        .iter()
        .zip(pair_meta.iter())
        .map(|((eta, _active), (wall, idle, active))| {
            json!({
                "begin_eta": eta,
                "actual_elapsed": wall,
                "idle_excluded": idle,
                "active_elapsed": active,
            })
        })
        .collect();
    let out = json!({
        "pairs": pair_objs,
        "session_count": session_count,
        "n_pairs": pairs.len(),
        "bias_factor": bias,
        "elapsed_ms": elapsed_ms,
    });
    crate::print_line(out);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn tempdir_path(suffix: &str) -> PathBuf {
        let mut p = std::env::temp_dir();
        let pid = std::process::id();
        #[expect(
            clippy::disallowed_methods,
            reason = "unique temporary directory name; no behaviour depends on the time"
        )]
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        p.push(format!("rust-beacons-test-{suffix}-{pid}-{nanos}"));
        fs::create_dir_all(&p).unwrap();
        p
    }

    fn s(x: &str) -> String {
        x.to_string()
    }

    #[test]
    fn bias_factor_empty_pairs_returns_none() {
        assert!(bias_factor(&[]).is_none());
    }

    #[test]
    fn bias_factor_all_nonpositive_eta_returns_none() {
        // All etas ≤ 0 → ratios is empty → returns None.
        let pairs = vec![(0.0, 5.0), (-1.0, 3.0)];
        assert!(bias_factor(&pairs).is_none());
    }

    #[test]
    fn bias_factor_odd_count_returns_middle() {
        let pairs = vec![(10.0, 5.0), (10.0, 10.0), (10.0, 20.0)];
        // ratios = [0.5, 1.0, 2.0] sorted → middle = 1.0
        assert_eq!(bias_factor(&pairs), Some(1.0));
    }

    #[test]
    fn bias_factor_even_count_averages_middle_two() {
        let pairs = vec![(10.0, 5.0), (10.0, 10.0), (10.0, 20.0), (10.0, 40.0)];
        // ratios sorted = [0.5, 1.0, 2.0, 4.0] → (1.0 + 2.0)/2 = 1.5
        assert_eq!(bias_factor(&pairs), Some(1.5));
    }

    #[test]
    fn compute_idle_in_window_too_few_events() {
        // <2 events → 0 idle.
        assert_eq!(compute_idle_in_window(&[], 0.0, 100.0), 0.0);
        assert_eq!(compute_idle_in_window(&[(10.0, true)], 0.0, 100.0), 0.0);
    }

    #[test]
    fn compute_idle_in_window_skips_non_user_gaps() {
        // Only gaps preceding a user-flagged event count.
        let events = vec![(10.0, false), (20.0, false), (30.0, false)];
        assert_eq!(compute_idle_in_window(&events, 0.0, 100.0), 0.0);
    }

    #[test]
    fn compute_idle_in_window_clips_to_window() {
        // Gap from 10..50 (40 seconds), clipped to window [20..40] = 20 seconds.
        let events = vec![(10.0, false), (50.0, true)];
        let idle = compute_idle_in_window(&events, 20.0, 40.0);
        assert!((idle - 20.0).abs() < 1e-9);
    }

    #[test]
    fn compute_idle_in_window_zero_when_outside_window() {
        // gap_hi <= gap_lo → idle stays zero.
        let events = vec![(10.0, false), (50.0, true)];
        let idle = compute_idle_in_window(&events, 100.0, 200.0);
        assert_eq!(idle, 0.0);
    }

    #[test]
    fn parse_latest_args_missing_session_id() {
        assert!(parse_latest_args(&[]).is_err());
    }

    #[test]
    fn parse_latest_args_unknown_flag() {
        assert!(parse_latest_args(&[s("--bogus")]).is_err());
    }

    #[test]
    fn parse_latest_args_extra_root_needs_value() {
        // Flag with no following value → error path.
        let r = parse_latest_args(&[s("--session-id"), s("x"), s("--extra-projects-root")]);
        assert!(r.is_err());
    }

    #[test]
    fn parse_latest_args_now_needs_numeric_value() {
        let r = parse_latest_args(&[s("--session-id"), s("x"), s("--now"), s("notanumber")]);
        assert!(r.is_err());
    }

    #[test]
    fn parse_latest_args_accepts_all_flags() {
        let r = parse_latest_args(&[
            s("--session-id"),
            s("abc"),
            s("--projects-root"),
            s("/tmp/p"),
            s("--extra-projects-root"),
            s("/tmp/q"),
            s("--no-config"),
            s("--now"),
            s("1.5"),
        ])
        .unwrap();
        assert_eq!(r.session_id, "abc");
        assert_eq!(r.projects_root, Some(PathBuf::from("/tmp/p")));
        assert_eq!(r.extra_projects_roots, vec![PathBuf::from("/tmp/q")]);
        assert_eq!(r.archive_roots, Vec::<PathBuf>::new());
        assert!(!r.read_config);
        assert_eq!(r.now_unix, Some(1.5));
    }

    #[test]
    fn parse_history_args_missing_period_errors() {
        assert!(parse_history_args(&[]).is_err());
    }

    #[test]
    fn parse_history_args_period_needs_value_and_parses() {
        assert!(parse_history_args(&[s("--period")]).is_err());
        assert!(parse_history_args(&[s("--period"), s("nope")]).is_err());
        let r = parse_history_args(&[s("--period"), s("60")]).unwrap();
        assert_eq!(r.period_seconds, 60);
    }

    #[test]
    fn parse_history_args_all_flag_value_errors() {
        for flag in [
            "--win-start",
            "--projects-root",
            "--extra-projects-root",
            "--archive-root",
            "--now",
        ] {
            assert!(
                parse_history_args(&[s("--period"), s("60"), s(flag)]).is_err(),
                "{} should error when value missing",
                flag
            );
        }
        assert!(parse_history_args(&[s("--period"), s("60"), s("--bogus")]).is_err());
    }

    #[test]
    fn parse_history_args_accepts_all_flags() {
        let r = parse_history_args(&[
            s("--period"),
            s("3600"),
            s("--win-start"),
            s("0"),
            s("--projects-root"),
            s("/tmp/p"),
            s("--extra-projects-root"),
            s("/tmp/q"),
            s("--no-config"),
            s("--now"),
            s("100.0"),
        ])
        .unwrap();
        assert_eq!(r.period_seconds, 3600);
        assert_eq!(r.win_start_unix, 0.0);
        assert_eq!(r.now_unix, Some(100.0));
        assert!(!r.read_config);
    }

    #[test]
    fn find_latest_in_path_returns_none_on_missing_file() {
        let re = beacon_re();
        let missing = PathBuf::from("/nonexistent/x.jsonl");
        assert!(find_latest_in_path(&missing, &re).is_none());
    }

    #[test]
    fn find_latest_in_path_picks_highest_ts_beacon() {
        let dir = tempdir_path("latest");
        let path = dir.join("session.jsonl");
        let line_a = r#"{"timestamp":"2025-01-01T00:00:00Z","message":{"role":"assistant","content":[{"type":"text","text":"<progress-beacon>{\"kind\":\"report\",\"eta_seconds\":1,\"summary\":\"a\"}</progress-beacon>"}]}}"#.to_string();
        let line_b = r#"{"timestamp":"2025-01-02T00:00:00Z","message":{"role":"assistant","content":[{"type":"text","text":"<progress-beacon>{\"kind\":\"report\",\"eta_seconds\":2,\"summary\":\"b\"}</progress-beacon>"}]}}"#.to_string();
        // Also include a non-assistant + a blank + a malformed JSON to exercise skip ladder.
        let lines =
            format!("\n   \n{{junk\n{{\"message\":{{\"role\":\"user\"}}}}\n{line_a}\n{line_b}\n");
        fs::write(&path, lines).unwrap();
        let re = beacon_re();
        let (b, ts) = find_latest_in_path(&path, &re).unwrap();
        assert_eq!(b.summary, "b");
        assert!(ts > 0.0);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn collect_session_events_open_error_returns_empty() {
        let re = beacon_re();
        let se = collect_session_events_in_path(&PathBuf::from("/no/such.jsonl"), &re);
        assert!(se.beacons.is_empty() && se.events.is_empty());
    }

    #[test]
    fn collect_session_events_separates_user_and_assistant() {
        let dir = tempdir_path("collect");
        let path = dir.join("session.jsonl");
        let body = concat!(
            // real user prompt
            r#"{"type":"user","timestamp":"2025-01-01T00:00:00Z","message":{"role":"user","content":"hello"}}"#,
            "\n",
            // tool_result user — should NOT count as a real user prompt
            r#"{"type":"user","timestamp":"2025-01-01T00:00:01Z","message":{"role":"user","content":[{"type":"tool_result"}]}}"#,
            "\n",
            // assistant with embedded beacon
            r#"{"timestamp":"2025-01-01T00:00:02Z","message":{"role":"assistant","content":[{"type":"text","text":"<progress-beacon>{\"kind\":\"begin\",\"eta_seconds\":10,\"summary\":\"x\"}</progress-beacon>"}]}}"#,
            "\n",
        );
        fs::write(&path, body).unwrap();
        let re = beacon_re();
        let se = collect_session_events_in_path(&path, &re);
        assert_eq!(se.beacons.len(), 1);
        // Three events: real user (true), tool_result user (false), assistant (false).
        assert_eq!(se.events.len(), 3);
        // Sorted ascending by timestamp.
        assert!(se.events[0].0 <= se.events[1].0);
        assert!(se.events[1].0 <= se.events[2].0);
        // The real-user flag is set on the first event.
        assert!(se.events[0].1, "first event should be real user prompt");
        // Tool-result user must NOT be flagged as real user.
        assert!(!se.events[1].1);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn discover_history_groups_parents_and_subagents() {
        // History discovery is shared transcript::discover_groups with the
        // mtime prune disabled; assert the no-prune call still finds both
        // parent and subagent layouts.
        let root = tempdir_path("hist-disc");
        let slug = root.join("slug");
        fs::create_dir_all(&slug).unwrap();
        fs::write(slug.join("sid-1.jsonl"), b"").unwrap();
        let subagents = slug.join("sid-2").join("subagents");
        fs::create_dir_all(&subagents).unwrap();
        fs::write(subagents.join("agent-x.jsonl"), b"").unwrap();
        let resolved = [crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let groups = crate::transcript::discover_groups(&resolved, f64::NEG_INFINITY, false);
        let k1 = ("slug".to_string(), "sid-1".to_string());
        let k2 = ("slug".to_string(), "sid-2".to_string());
        assert!(groups.contains_key(&k1));
        assert!(groups.contains_key(&k2));
        let _ = fs::remove_dir_all(&root);
    }

    /// The parallel walk keeps serial order: roots in argument order, and in
    /// each slug the parent names (.jsonl before .jsonl.zst) ahead of that
    /// slug's subagent transcripts. Non-matching files and dirs are ignored.
    #[test]
    fn discover_latest_paths_keeps_serial_order_across_roots() {
        let first = tempdir_path("latest-order-first");
        let second = tempdir_path("latest-order-second");
        let first_slug = first.join("slug");
        let first_subagents = first_slug.join("other-session").join("subagents");
        fs::create_dir_all(&first_subagents).unwrap();
        fs::write(first_slug.join("sid.jsonl"), b"").unwrap();
        fs::write(first_slug.join("sid.jsonl.zst"), b"").unwrap();
        fs::write(first_slug.join("unrelated.jsonl"), b"").unwrap();
        fs::write(first_subagents.join("agent-sid.jsonl"), b"").unwrap();
        fs::write(first_subagents.join("agent-sid.jsonl.zst"), b"").unwrap();
        fs::write(first.join("stray-file"), b"").unwrap();
        let second_subagents = second.join("slug").join("session").join("subagents");
        fs::create_dir_all(&second_subagents).unwrap();
        fs::write(second_subagents.join("agent-sid.jsonl"), b"").unwrap();
        let resolved = [
            crate::walker_roots::ResolvedRoot {
                path: first.clone(),
                from_archive: false,
            },
            crate::walker_roots::ResolvedRoot {
                path: second.clone(),
                from_archive: false,
            },
        ];
        let paths = discover_latest_paths(&resolved, "sid");
        let expected = vec![
            first_slug.join("sid.jsonl"),
            first_slug.join("sid.jsonl.zst"),
            first_subagents.join("agent-sid.jsonl"),
            first_subagents.join("agent-sid.jsonl.zst"),
            second_subagents.join("agent-sid.jsonl"),
        ];
        let _ = fs::remove_dir_all(&first);
        let _ = fs::remove_dir_all(&second);
        assert_eq!(paths, expected);
    }

    /// When two matching transcripts emit beacons at the exact same timestamp,
    /// the parallel scan still reduces in discovery order so the later-listed
    /// candidate wins.
    #[test]
    fn find_latest_in_roots_breaks_timestamp_tie_in_discovery_order() {
        let first = tempdir_path("latest-tie-first");
        let second = tempdir_path("latest-tie-second");
        let first_slug = first.join("slug");
        let second_subagents = second.join("slug").join("parent").join("subagents");
        fs::create_dir_all(&first_slug).unwrap();
        fs::create_dir_all(&second_subagents).unwrap();

        let line = |summary: &str| {
            format!(
                "{{\"type\":\"assistant\",\"timestamp\":\"2026-04-12T10:00:00Z\",\"message\":{{\"role\":\"assistant\",\"content\":[{{\"type\":\"text\",\"text\":\"<progress-beacon>{{\\\"kind\\\":\\\"report\\\",\\\"eta_seconds\\\":30,\\\"summary\\\":\\\"{summary}\\\"}}</progress-beacon>\"}}]}}}}\n"
            )
        };
        fs::write(first_slug.join("sid.jsonl"), line("first-parent")).unwrap();
        fs::write(
            second_subagents.join("agent-sid.jsonl"),
            line("second-subagent"),
        )
        .unwrap();

        let resolved = [
            crate::walker_roots::ResolvedRoot {
                path: first.clone(),
                from_archive: false,
            },
            crate::walker_roots::ResolvedRoot {
                path: second.clone(),
                from_archive: false,
            },
        ];
        let winner = find_latest_in_roots(&resolved, "sid");
        let _ = fs::remove_dir_all(&first);
        let _ = fs::remove_dir_all(&second);
        let (beacon, _) = winner.expect("expected a winning beacon");
        assert_eq!(beacon.summary, "second-subagent");
    }

    /// discover_latest_paths returns empty when the root directory is unreadable.
    #[cfg(unix)]
    #[test]
    fn os_specific_discover_latest_paths_unreadable_root_returns_empty() {
        use std::os::unix::fs::PermissionsExt;
        let root = tempdir_path("latest-unreadable-root");
        fs::set_permissions(&root, fs::Permissions::from_mode(0o000)).unwrap();
        let resolved = [crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let paths = discover_latest_paths(&resolved, "any-session");
        fs::set_permissions(&root, fs::Permissions::from_mode(0o755)).unwrap();
        let _ = fs::remove_dir_all(&root);
        assert!(paths.is_empty(), "unreadable root should yield no paths");
    }

    #[test]
    fn latest_paths_non_directory_slug_returns_empty() {
        let root = tempdir_path("latest-non-directory-slug");
        let bad_slug = root.join("bad-slug");
        fs::write(&bad_slug, b"").unwrap();
        let names = LatestNames {
            parents: [
                "target-session.jsonl".into(),
                "target-session.jsonl.zst".into(),
            ],
            subagents: [
                "agent-target-session.jsonl".into(),
                "agent-target-session.jsonl.zst".into(),
            ],
        };

        let paths = latest_paths_in_slug(&bad_slug, &names);

        let _ = fs::remove_dir_all(&root);
        assert!(paths.is_empty());
    }

    fn beacon_line(ts: &str, kind: &str, eta: Option<f64>, summary: &str) -> String {
        let b = match eta {
            Some(e) => format!(r#"{{"kind":"{kind}","eta_seconds":{e},"summary":"{summary}"}}"#),
            None => format!(r#"{{"kind":"{kind}","summary":"{summary}"}}"#),
        };
        let escaped = b.replace('"', "\\\"");
        format!(
            r#"{{"timestamp":"{ts}","message":{{"role":"assistant","content":[{{"type":"text","text":"<progress-beacon>{escaped}</progress-beacon>"}}]}}}}"#
        )
    }

    #[test]
    fn find_latest_from_tail_handles_lf_crlf_no_trailing_lf_and_malformed_tail() {
        let dir = tempdir_path("tail-edges");
        let re = beacon_re();

        // Empty file -> None
        let empty = dir.join("empty.jsonl");
        fs::write(&empty, b"").unwrap();
        assert!(find_latest_from_tail(&empty, 64, &re).is_none());

        // Single line without trailing LF
        let single = dir.join("single.jsonl");
        let l1 = beacon_line("2025-01-01T00:00:10Z", "end", None, "end-no-eta");
        fs::write(&single, &l1).unwrap();
        let (b, _) = find_latest_from_tail(&single, 64, &re).unwrap();
        assert_eq!(b.kind, "end");
        assert_eq!(b.eta_seconds, 0.0);
        assert_eq!(b.summary, "end-no-eta");

        // CRLF + earlier higher ts + later lower ts + malformed trailing record
        let crlf = dir.join("crlf.jsonl");
        let earlier = beacon_line("2025-01-01T00:00:20Z", "report", Some(20.0), "earlier-high");
        let tail = beacon_line("2025-01-01T00:00:10Z", "report", Some(10.0), "tail-low");
        let body = format!("{earlier}\r\n{tail}\r\n{{\"truncated\":");
        fs::write(&crlf, body).unwrap();
        // Use small chunk size (48 bytes) so lines cross multiple block boundaries
        let (b2, ts2) = find_latest_from_tail(&crlf, 48, &re).unwrap();
        assert_eq!(b2.summary, "tail-low");
        assert_eq!(ts2, parse_iso8601("2025-01-01T00:00:10Z").unwrap());

        // No valid beacon in file -> None
        let no_beacon = dir.join("nobeacon.jsonl");
        fs::write(&no_beacon, "{\"timestamp\":\"2025-01-01T00:00:00Z\",\"message\":{\"role\":\"assistant\",\"content\":[{\"type\":\"text\",\"text\":\"hi\"}]}}\n").unwrap();
        assert!(find_latest_from_tail(&no_beacon, 32, &re).is_none());

        let long_line = dir.join("long-line.jsonl");
        let long_record = format!(
            "{{\"timestamp\":\"2025-01-01T00:00:30Z\",\"message\":{{\"role\":\"assistant\",\"content\":[{{\"type\":\"text\",\"text\":\"{}\"}}]}}}}",
            "x".repeat(1024 * 1024)
        );
        fs::write(&long_line, format!("{tail}\n{long_record}\n")).unwrap();
        let (long_hit, _) = find_latest_from_tail(&long_line, 1024, &re).unwrap();
        assert_eq!(long_hit.summary, "tail-low");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn resolve_latest_fast_path_and_fallbacks() {
        let root1 = tempdir_path("fp-root1");
        let root2 = tempdir_path("fp-root2");
        let arch = tempdir_path("fp-arch");
        let re = beacon_re();

        // 1. Unique live plain parent overrides newer nested subagent and newer archive .zst twin
        let slug1 = root1.join("proj-a");
        fs::create_dir_all(slug1.join("other").join("subagents")).unwrap();
        let parent_path = slug1.join("sid1.jsonl");
        let l_high = beacon_line("2025-01-01T00:00:20Z", "report", Some(20.0), "earlier");
        let l_tail = beacon_line("2025-01-01T00:00:10Z", "report", Some(10.0), "tail-win");
        fs::write(&parent_path, format!("{l_high}\n{l_tail}\n")).unwrap();
        fs::write(
            slug1
                .join("other")
                .join("subagents")
                .join("agent-sid1.jsonl"),
            format!(
                "{}\n",
                beacon_line("2025-01-01T00:00:30Z", "report", Some(5.0), "nested")
            ),
        )
        .unwrap();

        let arch_slug = arch.join("proj-a");
        fs::create_dir_all(&arch_slug).unwrap();
        let zst_body = format!(
            "{}\n",
            beacon_line("2025-01-01T00:00:40Z", "report", Some(1.0), "archive-zst")
        );
        let compressed = zstd::encode_all(zst_body.as_bytes(), 1).unwrap();
        fs::write(arch_slug.join("sid1.jsonl.zst"), &compressed).unwrap();

        let roots_live_and_arch = [
            crate::walker_roots::ResolvedRoot {
                path: root1.clone(),
                from_archive: false,
            },
            crate::walker_roots::ResolvedRoot {
                path: arch.clone(),
                from_archive: true,
            },
        ];
        let (b, _) = resolve_latest(&roots_live_and_arch, "sid1", &re).unwrap();
        assert_eq!(b.summary, "tail-win");

        // 2. Subsequent append is visible on next lookup immediately
        let l_next = beacon_line("2025-01-01T00:00:25Z", "report", Some(5.0), "appended");
        fs::write(&parent_path, format!("{l_high}\n{l_tail}\n{l_next}\n")).unwrap();
        let (b_appended, _) = resolve_latest(&roots_live_and_arch, "sid1", &re).unwrap();
        assert_eq!(b_appended.summary, "appended");

        // 3. Multiple plain parents across roots -> fallback (highest ts wins, including archive zst)
        let slug2 = root2.join("proj-b");
        fs::create_dir_all(&slug2).unwrap();
        fs::write(
            slug2.join("sid1.jsonl"),
            format!(
                "{}\n",
                beacon_line("2025-01-01T00:00:05Z", "report", Some(9.0), "second-plain")
            ),
        )
        .unwrap();
        let roots_multi = [
            crate::walker_roots::ResolvedRoot {
                path: root1.clone(),
                from_archive: false,
            },
            crate::walker_roots::ResolvedRoot {
                path: root2.clone(),
                from_archive: false,
            },
            crate::walker_roots::ResolvedRoot {
                path: arch.clone(),
                from_archive: true,
            },
        ];
        let (b_multi, _) = resolve_latest(&roots_multi, "sid1", &re).unwrap();
        assert_eq!(b_multi.summary, "archive-zst");

        // 4. Archive-only plain parent -> fallback (highest ts wins, not physical tail)
        fs::write(
            arch_slug.join("archonly.jsonl"),
            format!("{l_high}\n{l_tail}\n"),
        )
        .unwrap();
        let roots_arch_only = [crate::walker_roots::ResolvedRoot {
            path: arch.clone(),
            from_archive: true,
        }];
        let (b_arch, _) = resolve_latest(&roots_arch_only, "archonly", &re).unwrap();
        assert_eq!(b_arch.summary, "earlier");

        // 5. Compressed-only fallback
        fs::write(arch_slug.join("zstonly.jsonl.zst"), &compressed).unwrap();
        let (b_zst, _) = resolve_latest(&roots_arch_only, "zstonly", &re).unwrap();
        assert_eq!(b_zst.summary, "archive-zst");

        // 6. Subagent-only fallback + parent with no valid beacon fallback
        fs::write(slug1.join("empty-parent.jsonl"), "not a beacon\n").unwrap();
        fs::write(
            slug1
                .join("other")
                .join("subagents")
                .join("agent-empty-parent.jsonl"),
            format!(
                "{}\n",
                beacon_line("2025-01-01T00:00:50Z", "end", None, "sub-fallback")
            ),
        )
        .unwrap();
        let roots_live_only = [crate::walker_roots::ResolvedRoot {
            path: root1.clone(),
            from_archive: false,
        }];
        let (b_sub, _) = resolve_latest(&roots_live_only, "empty-parent", &re).unwrap();
        assert_eq!(b_sub.summary, "sub-fallback");

        // 7. No parent at all -> None
        assert!(resolve_latest(&roots_live_only, "does-not-exist", &re).is_none());

        let _ = fs::remove_dir_all(&root1);
        let _ = fs::remove_dir_all(&root2);
        let _ = fs::remove_dir_all(&arch);
    }

    #[test]
    fn probe_error_falls_back_to_accessible_transcripts() {
        let live = tempdir_path("fp-probe-error-live");
        let unknown = tempdir_path("fp-probe-error-unknown");
        let slug = live.join("proj");
        fs::create_dir_all(slug.join("nested").join("subagents")).unwrap();
        fs::write(
            slug.join("sid1.jsonl"),
            format!(
                "{}\n",
                beacon_line("2025-01-01T00:00:10Z", "report", Some(10.0), "parent-tail")
            ),
        )
        .unwrap();
        fs::write(
            slug.join("nested")
                .join("subagents")
                .join("agent-sid1.jsonl"),
            format!(
                "{}\n",
                beacon_line("2025-01-01T00:00:30Z", "report", Some(5.0), "nested")
            ),
        )
        .unwrap();
        fs::remove_dir(&unknown).unwrap();
        fs::write(&unknown, b"").unwrap();

        let roots = [
            crate::walker_roots::ResolvedRoot {
                path: live.clone(),
                from_archive: false,
            },
            crate::walker_roots::ResolvedRoot {
                path: unknown.clone(),
                from_archive: false,
            },
        ];
        let result = resolve_latest(&roots, "sid1", &beacon_re());

        let _ = fs::remove_dir_all(&live);
        let _ = fs::remove_file(&unknown);
        assert_eq!(result.unwrap().0.summary, "nested");
    }

    #[test]
    fn fast_path_never_opens_decoys_or_reads_target_prefix() {
        struct CountingReader {
            inner: File,
            bytes_read: u64,
            min_offset: u64,
        }
        impl Read for CountingReader {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                let off = self.inner.stream_position()?;
                let n = self.inner.read(buf)?;
                if n > 0 {
                    self.bytes_read += n as u64;
                    if off < self.min_offset {
                        self.min_offset = off;
                    }
                }
                Ok(n)
            }
        }
        impl Seek for CountingReader {
            fn seek(&mut self, pos: SeekFrom) -> std::io::Result<u64> {
                self.inner.seek(pos)
            }
        }

        let root = tempdir_path("fp-decoy-counts");
        let slug = root.join("proj");
        fs::create_dir_all(slug.join("nested").join("subagents")).unwrap();

        // Create many decoys
        let filler = format!(
            "{{\"timestamp\":\"2025-01-01T00:00:00Z\",\"message\":{{\"role\":\"assistant\",\"content\":[{{\"type\":\"text\",\"text\":\"{}\"}}]}}}}\n",
            "x".repeat(500)
        );
        for i in 0..20 {
            fs::write(slug.join(format!("decoy-{i}.jsonl")), filler.repeat(50)).unwrap();
        }
        let target = slug.join("target-sid.jsonl");
        let target_body = format!(
            "{}{}\n",
            filler.repeat(400),
            beacon_line("2025-01-01T00:01:00Z", "report", Some(30.0), "tail-hit")
        );
        fs::write(&target, &target_body).unwrap();
        let target_len = target_body.len() as u64;

        let resolved = [crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let re = beacon_re();
        let mut opened: Vec<PathBuf> = Vec::new();
        let mut bytes_read: u64 = 0;
        let mut min_offset: u64 = u64::MAX;

        let res = read_unique_live_parent_tail(&resolved, "target-sid", |p| {
            opened.push(p.to_path_buf());
            let file = File::open(p).ok()?;
            let len = file.metadata().ok()?.len();
            let mut cr = CountingReader {
                inner: file,
                bytes_read: 0,
                min_offset: u64::MAX,
            };
            let hit = find_latest_from_tail_reader(&mut cr, len, 4096, &re);
            bytes_read = cr.bytes_read;
            min_offset = cr.min_offset;
            hit
        });

        let (b, _) = res.unwrap();
        assert_eq!(b.summary, "tail-hit");
        assert_eq!(opened, vec![target], "only target parent may be opened");
        assert!(
            bytes_read < target_len,
            "should read only tail, not full file"
        );
        assert!(min_offset > 0, "prefix of target file must never be read");

        let _ = fs::remove_dir_all(&root);
    }
}
