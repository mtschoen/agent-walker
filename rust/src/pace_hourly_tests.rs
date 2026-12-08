#![cfg(test)]

use std::fs;
use std::io;

use serde_json::{json, Value};

use super::*;

fn arguments(values: &[&str]) -> Vec<String> {
    values.iter().map(|value| (*value).to_owned()).collect()
}

#[test]
fn arguments_accept_all_flags_and_repeatable_roots() {
    let args = parse_args(&arguments(&[
        "--win-start",
        "12.5",
        "--now",
        "99",
        "--pool",
        "gemini",
        "--projects-root",
        "primary",
        "--extra-projects-root",
        "extra-one",
        "--extra-projects-root",
        "extra-two",
        "--archive-root",
        "archive-one",
        "--archive-root",
        "archive-two",
        "--no-config",
    ]))
    .unwrap()
    .unwrap();
    assert_eq!(args.win_start, 12.5);
    assert_eq!(args.now, Some(99.0));
    assert_eq!(args.pool, Some(Pool::Gemini));
    assert_eq!(args.projects_root, Some(PathBuf::from("primary")));
    assert_eq!(
        args.extra_projects_roots,
        [PathBuf::from("extra-one"), PathBuf::from("extra-two")]
    );
    assert_eq!(
        args.archive_roots,
        [PathBuf::from("archive-one"), PathBuf::from("archive-two")]
    );
    assert!(!args.read_config);
    let third_party = parse_args(&arguments(&["--win-start", "0", "--pool", "3p"]))
        .unwrap()
        .unwrap();
    assert_eq!(third_party.pool, Some(Pool::ThirdParty));
    assert!(third_party.read_config);
    assert!(third_party.now.is_none());
}

#[test]
fn arguments_reject_invalid_inputs_with_status_two() {
    for (flags, expected) in [
        (&[][..], "--win-start is required"),
        (&["--win-start"][..], "--win-start needs a value"),
        (&["--win-start", "x"][..], "--win-start: invalid number"),
        (&["--win-start", "NaN"][..], "--win-start: invalid number"),
        (
            &["--win-start", "0", "--now", "inf"][..],
            "--now: invalid number",
        ),
        (
            &["--win-start", "0", "--pool", "bogus"][..],
            "--pool: expected gemini or 3p",
        ),
        (
            &["--win-start", "0", "--period", "1"][..],
            "unknown flag: --period",
        ),
    ] {
        let flags = arguments(flags);
        assert_eq!(parse_args(&flags).err().as_deref(), Some(expected));
        assert_eq!(run(&flags), 2);
    }
    assert_eq!(
        run(&arguments(&["--win-start", "0", "--now", "3600000000"])),
        2
    );
    assert_eq!(run(&arguments(&["--version"])), 0);
}

#[test]
fn bucket_count_floors_clamps_and_caps() {
    for (start, now, expected) in [
        (0.0, 7199.0, Some(2)),
        (0.0, 7200.0, Some(3)),
        (100.0, 50.0, Some(1)),
        (0.0, 3_599_996_400.0, Some(1_000_000)),
        (0.0, 3_600_000_000.0, None),
    ] {
        assert_eq!(bucket_count(start, now), expected);
    }
}

fn claude(time: &str, identifier: Option<&str>, model: Option<&str>) -> Value {
    json!({
        "timestamp": time,
        "message": {"role":"assistant", "id":identifier, "model":model, "usage":{"input_tokens":1_000_000}}
    })
}

fn planner(time: &str, model: Option<&str>) -> Value {
    json!({"type":"PLANNER_RESPONSE","created_at":time,"model":model,"input_tokens":1_000_000})
}

fn write_lines(path: &PathBuf, lines: &[Value]) -> io::Result<()> {
    fs::create_dir_all(path.parent().expect("transcript parent"))?;
    let transcript = lines
        .iter()
        .map(Value::to_string)
        .collect::<Vec<_>>()
        .join("\r\n");
    fs::write(path, transcript)
}

fn append_bad_lines(path: &std::path::Path) -> io::Result<()> {
    fs::OpenOptions::new()
        .append(true)
        .open(path)?
        .write_all(b"\r\n\x7bbad json\n\xff\n\n")
}

#[expect(
    clippy::disallowed_methods,
    reason = "the elapsed_ms start the harness strips; no test asserts on it"
)]
fn started() -> Instant {
    Instant::now()
}

// Unique per call, like the other modules' tempdir_path helpers: a stale
// directory left by a crashed run whose pid is later reused cannot collide.
fn tempdir(label: &str) -> PathBuf {
    #[expect(
        clippy::disallowed_methods,
        reason = "unique temporary directory name; no behaviour depends on the time"
    )]
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |elapsed| elapsed.as_nanos());
    let directory = std::env::temp_dir().join(format!(
        "walker-hourly-{label}-{}-{nanos}",
        std::process::id()
    ));
    fs::create_dir_all(&directory).unwrap();
    directory
}

#[test]
fn hourly_walk_keeps_group_dedup_and_file_local_model_carry() {
    let root = tempdir("walk");
    let parent = root.join("parent.jsonl");
    let subagent = root.join("agent.jsonl");
    let opus = Some("CLAUDE-OPUS-5.5");
    let discarded_model = Some("carbon");
    let parent_turns = [
        claude("1970-01-01T00:00:00Z", Some("copy"), discarded_model),
        claude("bad timestamp", Some("copy"), discarded_model),
        claude("", Some("copy"), discarded_model),
        claude("1970-01-01T00:00:01Z", Some("copy"), opus),
        claude("1970-01-01T00:00:02Z", Some("copy"), discarded_model),
        claude("1970-01-01T01:00:01Z", None, Some("")),
        claude("1970-01-01T02:00:01Z", Some("overflow"), discarded_model),
        claude("1970-01-01T00:00:03Z", Some("overflow"), opus),
        claude("1970-01-01T00:00:04Z", None, None),
        json!({"message":{"role":"user"}}),
    ];
    write_lines(&parent, &parent_turns).unwrap();
    append_bad_lines(&parent).unwrap();
    let subagent_turns = [
        claude("1970-01-01T00:00:05Z", Some("copy"), opus),
        claude("1970-01-01T00:00:06Z", None, None),
    ];
    write_lines(&subagent, &subagent_turns).unwrap();
    let paths = [parent, subagent, root.join("missing.jsonl")];
    let settings = WalkSettings {
        win_start: 1.0,
        buckets: 2,
        pool: None,
    };
    let buckets = walk_group(&paths, &settings);
    fs::remove_dir_all(root).unwrap();
    assert_eq!(buckets, BTreeMap::from([(0, 15.0), (1, 4.0)]));
}

#[test]
fn pool_filters_use_antigravity_and_the_carried_model() {
    let root = tempdir("pools");
    let path = root.join("transcript.jsonl");
    write_lines(
        &path,
        &[
            planner("1970-01-01T00:00:01Z", Some("cArBoN")),
            planner("1970-01-01T00:00:02Z", None),
            planner("1970-01-01T01:00:00Z", Some("gemini-CLAUDE-OPUS-5.5")),
            planner("1970-01-01T01:00:01Z", Some("unclassified")),
            claude("1970-01-01T01:00:02Z", None, Some("carbon")),
        ],
    )
    .unwrap();
    for (pool, expected) in [
        (Some(Pool::Gemini), BTreeMap::from([(0, 16.0)])),
        (Some(Pool::ThirdParty), BTreeMap::from([(1, 4.0)])),
        (None, BTreeMap::from([(0, 16.0), (1, 15.0)])),
    ] {
        let settings = WalkSettings {
            win_start: 0.0,
            buckets: 2,
            pool,
        };
        assert_eq!(walk_group(std::slice::from_ref(&path), &settings), expected);
    }
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn output_merges_groups_and_includes_turns_after_now_in_the_last_bucket() {
    let root = tempdir("output");
    write_lines(
        &root.join("first/session.jsonl"),
        &[
            claude("1970-01-01T02:00:02Z", Some("shared"), None),
            claude("1970-01-01T03:00:02Z", None, Some("carbon")),
        ],
    )
    .unwrap();
    write_lines(
        &root.join("second/session.jsonl"),
        &[claude(
            "1970-01-01T02:01:00Z",
            Some("shared"),
            Some("carbon"),
        )],
    )
    .unwrap();
    let output = calculate(
        Args {
            win_start: 1.125,
            now: Some(7202.0),
            pool: None,
            projects_root: Some(root.clone()),
            extra_projects_roots: vec![],
            archive_roots: vec![],
            read_config: false,
        },
        started(),
    )
    .unwrap();
    fs::remove_dir_all(root).unwrap();
    assert_eq!(output.hourly, [0.0, 0.0, 11.0]);
    let json = serde_json::to_string(&output).unwrap();
    assert!(json.starts_with(
        r#"{"hourly":[0.0,0.0,11.0],"win_start":1.125,"buckets":3,"files_walked":2,"groups":2,"elapsed_ms":"#
    ));
}

#[test]
fn missing_root_with_default_now_emits_a_zero_bucket() {
    let root = tempdir("empty");
    let output = calculate(
        Args {
            win_start: 1e12,
            now: None,
            pool: None,
            projects_root: Some(root.join("missing")),
            extra_projects_roots: vec![],
            archive_roots: vec![],
            read_config: false,
        },
        started(),
    )
    .unwrap();
    fs::remove_dir_all(root).unwrap();
    assert_eq!(output.hourly, [0.0]);
    assert_eq!((output.groups, output.files_walked), (0, 0));
}

#[test]
fn the_parent_copy_of_a_duplicated_id_counts_before_the_subagent_copy() {
    // SPEC "Discovery": the parent transcript walks first, so its copy of id
    // x (hour 0, 1M tokens) counts and the subagent copy (hour 1, 2M tokens)
    // is the duplicate, whatever order the filesystem lists them in.
    let root = tempdir("walk-order");
    let turn = |time: &str, tokens: u64| json!({"timestamp":time,"message":{"role":"assistant","id":"x","model":"claude-sonnet-4","usage":{"input_tokens":tokens}}});
    write_lines(
        &root.join("proj/s1/subagents/agent-q.jsonl"),
        &[turn("1970-01-01T01:01:40Z", 2_000_000)],
    )
    .unwrap();
    write_lines(
        &root.join("proj/s1.jsonl"),
        &[turn("1970-01-01T00:00:10Z", 1_000_000)],
    )
    .unwrap();
    let output = calculate(
        Args {
            win_start: 0.0,
            now: Some(7199.0),
            pool: None,
            projects_root: Some(root.clone()),
            extra_projects_roots: vec![],
            archive_roots: vec![],
            read_config: false,
        },
        started(),
    )
    .unwrap();
    fs::remove_dir_all(root).unwrap();
    assert_eq!(output.hourly, [3.0, 0.0]);
    assert_eq!((output.groups, output.files_walked), (1, 2));
}
