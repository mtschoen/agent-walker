use std::collections::{BTreeMap, HashSet};
use std::io::{BufRead, Write};
use std::path::PathBuf;
use std::time::Instant;

use rayon::prelude::*;
use serde::Serialize;

use crate::model_selection::TurnReader;
use crate::pricing::cost_for;
use crate::transcript::discover_groups;
use crate::{current_unix, parse_iso8601, walker_roots};

const SECONDS_PER_HOUR: f64 = 3600.0;
const MAXIMUM_BUCKETS: usize = 1_000_000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Pool {
    None,
    Gemini,
    ThirdParty,
}

pub fn pool_for_model(model: &str) -> Pool {
    let model = model.to_ascii_lowercase();
    let contains_any = |needles: &[&str]| needles.iter().any(|needle| model.contains(needle));
    if contains_any(&["claude", "opus", "sonnet", "haiku", "fable", "mythos"]) {
        Pool::ThirdParty
    } else if contains_any(&[
        "gemini",
        "orchestrator",
        "carbon",
        "neon",
        "argon",
        "hydrogen",
        "flash",
    ]) {
        Pool::Gemini
    } else {
        Pool::None
    }
}

struct Args {
    win_start: f64,
    now: Option<f64>,
    pool: Option<Pool>,
    projects_root: Option<PathBuf>,
    extra_projects_roots: Vec<PathBuf>,
    archive_roots: Vec<PathBuf>,
    read_config: bool,
}

fn parse_args(raw: &[String]) -> Result<Option<Args>, String> {
    let mut win_start = None;
    let mut args = Args {
        win_start: 0.0,
        now: None,
        pool: None,
        projects_root: None,
        extra_projects_roots: Vec::new(),
        archive_roots: Vec::new(),
        read_config: true,
    };
    let mut flags = raw.iter();
    while let Some(flag) = flags.next() {
        let mut value = || flags.next().ok_or_else(|| format!("{flag} needs a value"));
        let mut number = || {
            value()?
                .parse::<f64>()
                .ok()
                .filter(|number| number.is_finite())
                .ok_or_else(|| format!("{flag}: invalid number"))
        };
        match flag.as_str() {
            "--win-start" => win_start = Some(number()?),
            "--now" => args.now = Some(number()?),
            "--pool" => {
                args.pool = Some(match value()?.as_str() {
                    "gemini" => Pool::Gemini,
                    "3p" => Pool::ThirdParty,
                    _ => return Err("--pool: expected gemini or 3p".into()),
                });
            }
            "--projects-root" => args.projects_root = Some(PathBuf::from(value()?)),
            "--extra-projects-root" => args.extra_projects_roots.push(PathBuf::from(value()?)),
            "--archive-root" => args.archive_roots.push(PathBuf::from(value()?)),
            "--no-config" => args.read_config = false,
            "--version" => return Ok(None),
            _ => return Err(format!("unknown flag: {flag}")),
        }
    }
    args.win_start = win_start.ok_or("--win-start is required")?;
    Ok(Some(args))
}

fn bucket_count(win_start: f64, now: f64) -> Option<usize> {
    let count = ((now - win_start) / SECONDS_PER_HOUR).floor() + 1.0;
    (count <= MAXIMUM_BUCKETS as f64).then(|| count.max(1.0) as usize)
}

struct WalkSettings {
    win_start: f64,
    buckets: usize,
    pool: Option<Pool>,
}

type SparseBuckets = BTreeMap<usize, f64>;

fn walk_group(paths: &[PathBuf], settings: &WalkSettings) -> SparseBuckets {
    let mut hourly = SparseBuckets::new();
    let mut seen = HashSet::new();
    let mut line = Vec::with_capacity(8 * 1024);

    for path in paths {
        let Some(mut reader) = crate::archive::open_transcript(path) else {
            continue;
        };
        let mut model = String::new();
        let mut turns = TurnReader::default();
        loop {
            line.clear();
            if !matches!(reader.read_until(b'\n', &mut line), Ok(1..)) {
                break;
            }
            if let Some((index, cost)) =
                accept_line(&line, settings, &mut seen, &mut model, &mut turns)
            {
                *hourly.entry(index).or_default() += cost;
            }
        }
    }
    hourly
}

fn accept_line(
    line: &[u8],
    settings: &WalkSettings,
    seen: &mut HashSet<String>,
    model: &mut String,
    turns: &mut TurnReader,
) -> Option<(usize, f64)> {
    let turn = turns.read(std::str::from_utf8(line).ok()?)?;
    if turn
        .message_id
        .as_ref()
        .is_some_and(|identifier| seen.contains(identifier))
    {
        return None;
    }
    let timestamp = parse_iso8601(turn.timestamp.as_deref()?)?;
    if timestamp < settings.win_start {
        return None;
    }
    // Time-valid turns claim their IDs and update carry before pool and bucket filtering.
    if let Some(identifier) = turn.message_id {
        seen.insert(identifier);
    }
    if let Some(current) = turn.model.filter(|current| !current.is_empty()) {
        *model = current;
    }
    if settings
        .pool
        .is_some_and(|pool| !turn.is_antigravity || pool_for_model(model) != pool)
    {
        return None;
    }
    // The bucket bound, not now, decides whether a future turn contributes.
    let index = ((timestamp - settings.win_start) / SECONDS_PER_HOUR).floor() as usize;
    (index < settings.buckets).then(|| (index, cost_for(&turn.usage, model)))
}

fn merge_sparse(hourly: &mut [f64], sparse: SparseBuckets) {
    for (index, cost) in sparse {
        hourly[index] += cost;
    }
}

#[derive(Serialize)]
struct Output {
    hourly: Vec<f64>,
    win_start: f64,
    buckets: usize,
    files_walked: usize,
    groups: usize,
    elapsed_ms: u128,
}

fn calculate(args: Args, started: Instant) -> Result<Output, String> {
    let now = args.now.unwrap_or_else(current_unix);
    let buckets = bucket_count(args.win_start, now)
        .ok_or_else(|| format!("window too long (more than {MAXIMUM_BUCKETS} hourly buckets between --win-start and --now)"))?;
    let settings = WalkSettings {
        win_start: args.win_start,
        buckets,
        pool: args.pool,
    };
    let roots = walker_roots::resolve_roots(
        args.projects_root,
        &args.extra_projects_roots,
        &args.archive_roots,
        args.read_config,
    );
    let pool = crate::walk_pool();
    // Discovery runs inside the walk pool so its parallel slug scan does not
    // start rayon's global pool as a second pool on every spawn.
    let groups = pool.install(|| discover_groups(&roots, args.win_start, true));
    let files_walked = groups.values().map(Vec::len).sum();
    let mut group_paths: Vec<_> = groups.into_iter().collect();
    group_paths.sort_unstable_by(|(left, _), (right, _)| left.cmp(right));

    let results: Vec<_> = pool.install(|| {
        group_paths
            .par_iter()
            .map(|(_, paths)| walk_group(paths, &settings))
            .collect()
    });
    let mut hourly = vec![0.0; buckets];
    for sparse in results {
        merge_sparse(&mut hourly, sparse);
    }
    Ok(Output {
        hourly,
        win_start: args.win_start,
        buckets,
        files_walked,
        groups: group_paths.len(),
        elapsed_ms: started.elapsed().as_millis(),
    })
}

// Every write ignores its error: println!/eprintln! panic on a closed pipe,
// and the release profile aborts on panic.
fn usage_error(error: &str) -> i32 {
    let mut stderr = std::io::stderr().lock();
    let _ = writeln!(stderr, "walker: pace-hourly: {error}");
    let _ = writeln!(stderr, "usage: agent-walker pace-hourly --win-start <unix> [--now <unix>] [--pool gemini|3p] [root flags]");
    2
}

pub fn run(raw: &[String]) -> i32 {
    #[expect(
        clippy::disallowed_methods,
        reason = "feeds only the elapsed_ms output field the harness strips"
    )]
    let started = Instant::now();
    let args = match parse_args(raw) {
        Ok(Some(args)) => args,
        Ok(None) => {
            let _ = writeln!(
                std::io::stdout().lock(),
                "rust/{}",
                env!("CARGO_PKG_VERSION")
            );
            return 0;
        }
        Err(error) => return usage_error(&error),
    };
    match calculate(args, started) {
        Ok(output) => {
            let line = serde_json::to_string(&output).expect("hourly totals serialize");
            let _ = writeln!(std::io::stdout().lock(), "{line}");
            0
        }
        Err(error) => usage_error(&error),
    }
}

#[cfg(test)]
#[path = "pace_hourly_tests.rs"]
mod tests;
