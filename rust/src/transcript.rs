// Session-group discovery shared by cost, events, pace-hourly and beacons-history.
// Over 500 lines only because its unit tests are inline; the code above `mod tests` is about 290 lines.

use rayon::prelude::*;
use std::collections::{HashMap, HashSet};
use std::fs::{read_dir, DirEntry};
use std::io::Write;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::walker_roots::ResolvedRoot;

type Groups = HashMap<(String, String), Vec<PathBuf>>;
const ANTIGRAVITY_SLUG: &str = "antigravity";
const COMPRESSED_EXTENSION: &[u8] = b".zst";

/// One session group's files while discovery is still running. The walk
/// order is fixed by SPEC "Discovery": the parent transcript first, then the
/// subagent transcripts in ascending byte order of their logical file name
/// (the name with any `.zst` suffix removed), so dedup picks the same copy of
/// a duplicated message id on every filesystem.
#[derive(Default)]
struct GroupFiles {
    parent: Option<PathBuf>,
    subagents: Vec<PathBuf>,
}

impl GroupFiles {
    fn into_walk_order(self) -> Vec<PathBuf> {
        let GroupFiles {
            parent,
            mut subagents,
        } = self;
        subagents.sort_unstable_by(|left, right| logical_name(left).cmp(logical_name(right)));
        let mut ordered = Vec::with_capacity(subagents.len() + 1);
        ordered.extend(parent);
        ordered.append(&mut subagents);
        ordered
    }
}

/// The file name's bytes without a trailing `.zst`, so an archived
/// `agent-a.jsonl.zst` orders exactly where a live `agent-a.jsonl` would.
fn logical_name(path: &std::path::Path) -> &[u8] {
    let name = path
        .file_name()
        .map_or(&[][..], |name| name.as_encoded_bytes());
    name.strip_suffix(COMPRESSED_EXTENSION).unwrap_or(name)
}

/// True when the entry's mtime is readable and earlier than `earliest`.
/// Unreadable mtimes err on the side of inclusion (matches the prior glob
/// path and C++'s mtimeAtOrAfter). Uses DirEntry::metadata so the stat comes
/// from the directory scan's own data where the platform provides it.
pub(crate) fn entry_mtime_before(entry: &DirEntry, earliest: f64) -> bool {
    // and_then folds the unreadable-metadata and no-mtime failures into one
    // arm (reachable when the entry is deleted after listing); a pre-epoch
    // mtime fails duration_since. All failures err on the side of inclusion.
    mtime_before(entry.metadata().and_then(|meta| meta.modified()), earliest)
}

fn mtime_before(modified: std::io::Result<SystemTime>, earliest: f64) -> bool {
    match modified {
        Ok(mtime) => match mtime.duration_since(UNIX_EPOCH) {
            Ok(d) => d.as_secs_f64() < earliest,
            Err(_) => false,
        },
        Err(_) => false,
    }
}

/// Discover all `.jsonl` files under `roots`, grouped by `(slug, session_id)`.
/// Files whose mtime is earlier than `earliest` are skipped (fast-path prune);
/// pass `f64::NEG_INFINITY` to disable the prune (skips the stat entirely).
///
/// Single fused walk per slug dir: parents (`<slug>/<sid>.jsonl`) and
/// subagents (`<slug>/<session>/subagents/agent-*.jsonl`) are classified in
/// one directory pass, replacing the prior two-glob approach that re-read
/// every slug dir twice and paid an extra stat per file.
/// `(slug, session_id, agent_id)`. `agent_id` is None for a parent transcript.
pub(crate) type SessionKey = (String, String, Option<String>);

pub(crate) fn discover_groups(
    roots: &[ResolvedRoot],
    earliest: f64,
    include_antigravity: bool,
) -> Groups {
    let mut groups: HashMap<(String, String), GroupFiles> = HashMap::new();
    let mut claimed: HashSet<SessionKey> = HashSet::new();
    let prune = earliest > f64::NEG_INFINITY;

    for root in roots {
        // Counted only for archive-expanded roots. A live root ignores stray
        // files silently, as it always has: cost mode runs on every status
        // line tick and must not gain stderr from a stray file in the live
        // tree. See SPEC "Discovery".
        let mut skipped_suffixes: u64 = 0;
        let slug_dirs: Vec<DirEntry> = match read_dir(&root.path) {
            Ok(entries) => entries
                .flatten()
                .filter(|entry| entry.file_type().map(|kind| kind.is_dir()).unwrap_or(false))
                .collect(),
            Err(_) => continue,
        };
        // Directory listing is a round trip per dir, so slugs are scanned in
        // parallel; the indexed collect keeps listing order, and claims are
        // then applied serially in that order, exactly as a serial walk would.
        let scans: Vec<SlugScan> = slug_dirs
            .par_iter()
            .map(|slug_entry| scan_slug(slug_entry, earliest, prune))
            .collect();
        for scan in scans {
            skipped_suffixes += scan.skipped_suffixes;
            let slug = scan.slug;
            for found in scan.found {
                match found {
                    Found::Parent { session_id, path } => {
                        let key = (slug.clone(), session_id.clone(), None);
                        if !claimed.insert(key) {
                            continue;
                        }
                        groups.entry((slug.clone(), session_id)).or_default().parent = Some(path);
                    }
                    Found::Subagent {
                        session_id,
                        agent_id,
                        path,
                    } => {
                        let key = (slug.clone(), session_id.clone(), Some(agent_id));
                        if !claimed.insert(key) {
                            continue;
                        }
                        groups
                            .entry((slug.clone(), session_id))
                            .or_default()
                            .subagents
                            .push(path);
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

    if include_antigravity {
        add_antigravity_groups(roots, earliest, prune, &mut claimed, &mut groups);
    }
    groups
        .into_iter()
        .map(|(key, files)| (key, files.into_walk_order()))
        .collect()
}

/// One transcript a slug scan found, before session claims are applied.
enum Found {
    Parent {
        session_id: String,
        path: PathBuf,
    },
    Subagent {
        session_id: String,
        agent_id: String,
        path: PathBuf,
    },
}

/// One slug dir's transcripts in listing order, past the suffix and mtime
/// filters, which do not depend on claims.
struct SlugScan {
    slug: String,
    found: Vec<Found>,
    skipped_suffixes: u64,
}

fn scan_slug(slug_entry: &DirEntry, earliest: f64, prune: bool) -> SlugScan {
    let mut scan = SlugScan {
        slug: slug_entry.file_name().to_string_lossy().to_string(),
        found: Vec::new(),
        skipped_suffixes: 0,
    };
    let entries = match read_dir(slug_entry.path()) {
        Ok(entries) => entries,
        Err(_) => return scan,
    };
    for (entry, file_type) in entries
        .flatten()
        .filter_map(|entry| entry.file_type().ok().map(|kind| (entry, kind)))
    {
        if file_type.is_file() {
            let name = entry.file_name();
            let name = name.to_string_lossy();
            let Some(session_id) = crate::archive::parent_session_id(&name) else {
                scan.skipped_suffixes += 1;
                continue;
            };
            if prune && entry_mtime_before(&entry, earliest) {
                continue;
            }
            scan.found.push(Found::Parent {
                session_id: session_id.to_string(),
                path: entry.path(),
            });
        } else if file_type.is_dir() {
            let session_id = entry.file_name().to_string_lossy().to_string();
            let sub_entries = match read_dir(entry.path().join("subagents")) {
                Ok(entries) => entries,
                Err(_) => continue,
            };
            for sub in sub_entries.flatten() {
                if !sub.file_type().map(|kind| kind.is_file()).unwrap_or(false) {
                    continue;
                }
                let sub_name = sub.file_name();
                let sub_name = sub_name.to_string_lossy();
                let Some(agent_id) = crate::archive::subagent_agent_id(&sub_name) else {
                    scan.skipped_suffixes += 1;
                    continue;
                };
                if prune && entry_mtime_before(&sub, earliest) {
                    continue;
                }
                scan.found.push(Found::Subagent {
                    session_id: session_id.clone(),
                    agent_id: agent_id.to_string(),
                    path: sub.path(),
                });
            }
        }
    }
    scan
}

fn add_antigravity_groups(
    roots: &[ResolvedRoot],
    earliest: f64,
    prune: bool,
    claimed: &mut HashSet<SessionKey>,
    groups: &mut HashMap<(String, String), GroupFiles>,
) {
    // Run after Claude discovery so its parent files keep their claims.
    for brain in roots
        .iter()
        .filter_map(|root| read_dir(&root.path).ok())
        .flatten()
        .flatten()
    {
        let directory = brain.path();
        if !directory.is_dir() {
            continue;
        }
        let path = directory
            .join(".system_generated")
            .join("logs")
            .join("transcript.jsonl");
        let Ok(metadata) = path.metadata() else {
            continue;
        };
        if !metadata.is_file() || (prune && mtime_before(metadata.modified(), earliest)) {
            continue;
        }
        let identifier = brain.file_name().to_string_lossy().into_owned();
        let slug = ANTIGRAVITY_SLUG.to_owned();
        if claimed.insert((slug.clone(), identifier.clone(), None)) {
            groups.entry((slug, identifier)).or_default().parent = Some(path);
        }
    }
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
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        p.push(format!("rust-transcript-test-{suffix}-{pid}-{nanos}"));
        fs::create_dir_all(&p).unwrap();
        p
    }

    #[test]
    fn antigravity_discovery_is_opt_in_and_claims_the_first_fresh_file() {
        use std::time::Duration;

        let base = tempdir_path("antigravity");
        let primary = base.join("primary");
        let extra = base.join("extra");
        let transcript = |root: &std::path::Path, brain: &str| {
            root.join(brain)
                .join(".system_generated/logs/transcript.jsonl")
        };
        let first = transcript(&primary, "brain");
        let second = transcript(&extra, "brain");
        for (path, modified) in [(&first, 100), (&second, 200)] {
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::File::create(path)
                .unwrap()
                .set_modified(UNIX_EPOCH + Duration::from_secs(modified))
                .unwrap();
        }
        fs::create_dir_all(primary.join("no-transcript")).unwrap();
        fs::create_dir_all(transcript(&primary, "not-a-file")).unwrap();
        fs::write(primary.join("not-a-directory"), "").unwrap();
        let roots = [
            ResolvedRoot {
                path: base.join("missing"),
                from_archive: false,
            },
            ResolvedRoot {
                path: primary,
                from_archive: false,
            },
            ResolvedRoot {
                path: extra,
                from_archive: true,
            },
        ];
        let key = (ANTIGRAVITY_SLUG.to_string(), "brain".to_string());
        assert!(discover_groups(&roots, f64::NEG_INFINITY, false).is_empty());
        assert_eq!(
            discover_groups(&roots, f64::NEG_INFINITY, true),
            Groups::from([(key.clone(), vec![first])])
        );
        assert_eq!(
            discover_groups(&roots, 150.0, true),
            Groups::from([(key, vec![second])])
        );
        assert!(discover_groups(&roots, 300.0, true).is_empty());
        fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn discover_groups_prunes_old_mtimes() {
        // Cover lines 96/122 (mtime < earliest continue). We pass an
        // `earliest` far in the future, so the just-created file's mtime
        // is necessarily below it and the entry is pruned.
        let root = tempdir_path("prune");
        let slug = root.join("test-slug");
        fs::create_dir_all(&slug).unwrap();
        fs::write(slug.join("session-1.jsonl"), b"").unwrap();
        // Mirror in a subagent layout to cover the second prune branch.
        let subagents = slug.join("session-2").join("subagents");
        fs::create_dir_all(&subagents).unwrap();
        fs::write(subagents.join("agent-a.jsonl"), b"").unwrap();

        let far_future = 1.0e12;
        let resolved = [crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let groups = discover_groups(&resolved, far_future, false);
        assert!(
            groups.is_empty(),
            "future cutoff should prune everything, got {:?}",
            groups
        );
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn discover_groups_includes_subagent_files() {
        let root = tempdir_path("subagent");
        let session_dir = root.join("slug").join("session-1");
        let subagents = session_dir.join("subagents");
        fs::create_dir_all(&subagents).unwrap();
        let agent_file = subagents.join("agent-aaa.jsonl");
        fs::write(&agent_file, b"").unwrap();
        let resolved = [crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let groups = discover_groups(&resolved, 0.0, false);
        // Subagent file should be discovered under (slug, session-1).
        let key = ("slug".to_string(), "session-1".to_string());
        assert!(
            groups.contains_key(&key),
            "expected key in {:?}",
            groups.keys().collect::<Vec<_>>()
        );
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn discover_groups_empty_when_no_roots() {
        let groups = discover_groups(&[], 0.0, false);
        assert!(groups.is_empty());
    }

    /// entry_mtime_before fallthrough: a file whose mtime is before the Unix
    /// epoch causes duration_since(UNIX_EPOCH) to fail, so the function falls
    /// through to `false` (err on inclusion).
    #[cfg(unix)]
    #[test]
    fn os_specific_entry_mtime_before_deleted_entry_returns_false() {
        // Deleting the file after listing makes DirEntry::metadata() fail
        // (it stats lazily) -> the folded Err arm errs on inclusion.
        let root = tempdir_path("mtime-deleted");
        let file_path = root.join("gone.jsonl");
        fs::write(&file_path, b"").unwrap();
        let entry = std::fs::read_dir(&root)
            .expect("read_dir")
            .flatten()
            .next()
            .expect("one entry");
        fs::remove_file(&file_path).unwrap();
        assert!(!entry_mtime_before(&entry, f64::MAX));
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn entry_mtime_before_pre_epoch_mtime_returns_false() {
        use std::time::Duration;
        let root = tempdir_path("mtime-pre-epoch");
        let file_path = root.join("sentinel.jsonl");
        fs::write(&file_path, b"").unwrap();

        // Attempt to set mtime before the Unix epoch. If the filesystem or OS
        // rejects the time (e.g. FAT32 clamps at 1980), skip rather than fail.
        let pre_epoch = SystemTime::UNIX_EPOCH
            .checked_sub(Duration::from_secs(86400))
            .expect("UNIX_EPOCH - 1 day overflows SystemTime");
        if fs::File::open(&file_path)
            .ok()
            .and_then(|f| f.set_modified(pre_epoch).ok())
            .is_none()
        {
            eprintln!("skip: set_modified(pre-epoch) not supported on this filesystem");
            let _ = fs::remove_dir_all(&root);
            return;
        }

        // Obtain a DirEntry via read_dir so we call the real entry_mtime_before.
        let entry = std::fs::read_dir(&root)
            .expect("read_dir")
            .flatten()
            .next()
            .expect("one entry");

        // Positive cutoff: a fixed, ordinary timestamp. duration_since(UNIX_EPOCH)
        // will fail for the pre-epoch mtime, so entry_mtime_before must return
        // false (include the file) rather than treating it as old.
        let cutoff = 1_700_000_000.0;
        assert!(
            !entry_mtime_before(&entry, cutoff),
            "pre-epoch mtime should fall through to false (err on inclusion)"
        );
        let _ = fs::remove_dir_all(&root);
    }

    /// discover_groups returns empty when the root directory is unreadable.
    #[cfg(unix)]
    #[test]
    fn os_specific_discover_groups_unreadable_root_returns_empty() {
        use std::os::unix::fs::PermissionsExt;
        let root = tempdir_path("unreadable-root");
        fs::set_permissions(&root, fs::Permissions::from_mode(0o000)).unwrap();
        let resolved = [crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let groups = discover_groups(&resolved, f64::NEG_INFINITY, false);
        // Restore before cleanup so the temp dir removal succeeds.
        fs::set_permissions(&root, fs::Permissions::from_mode(0o755)).unwrap();
        let _ = fs::remove_dir_all(&root);
        assert!(groups.is_empty(), "unreadable root should yield no groups");
    }

    /// discover_groups skips a slug directory that is unreadable.
    #[cfg(unix)]
    #[test]
    fn os_specific_discover_groups_unreadable_slug_dir_skipped() {
        use std::os::unix::fs::PermissionsExt;
        let root = tempdir_path("unreadable-slug");
        let slug = root.join("bad-slug");
        fs::create_dir_all(&slug).unwrap();
        let good_slug = root.join("good-slug");
        fs::create_dir_all(&good_slug).unwrap();
        fs::write(good_slug.join("session-ok.jsonl"), b"").unwrap();
        fs::set_permissions(&slug, fs::Permissions::from_mode(0o000)).unwrap();

        let resolved = [crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let groups = discover_groups(&resolved, f64::NEG_INFINITY, false);

        fs::set_permissions(&slug, fs::Permissions::from_mode(0o755)).unwrap();
        let _ = fs::remove_dir_all(&root);

        // The bad slug is skipped; the good slug's file is discovered.
        let bad_key = ("bad-slug".to_string(), "session-ok".to_string());
        assert!(
            !groups.contains_key(&bad_key),
            "bad slug should be absent from groups"
        );
        let good_key = ("good-slug".to_string(), "session-ok".to_string());
        assert!(
            groups.contains_key(&good_key),
            "good slug should be present in groups"
        );
    }

    /// discover_groups falls through the "neither file nor dir" branch for a
    /// dangling symlink: file_type() for a symlink returns the symlink's own
    /// type, which is neither is_file() nor is_dir(), so it is skipped.
    #[cfg(unix)]
    #[test]
    fn os_specific_discover_groups_dangling_symlink_skipped() {
        use std::os::unix::fs::symlink;
        let root = tempdir_path("dangling-symlink");
        let slug = root.join("slug-a");
        fs::create_dir_all(&slug).unwrap();
        symlink("/nonexistent/target.jsonl", slug.join("dangling.jsonl")).unwrap();

        let resolved = [crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let groups = discover_groups(&resolved, f64::NEG_INFINITY, false);
        let _ = fs::remove_dir_all(&root);

        // The dangling symlink should not produce any group entry.
        assert!(
            groups.is_empty(),
            "dangling symlink should be skipped, got {:?}",
            groups
        );
    }

    #[test]
    fn discover_groups_accepts_compressed_transcripts() {
        let root = tempdir_path("compressed");
        let slug = root.join("slug-a");
        let subagents = slug.join("session-1").join("subagents");
        fs::create_dir_all(&subagents).unwrap();
        fs::write(slug.join("session-1.jsonl.zst"), b"").unwrap();
        fs::write(subagents.join("agent-aaa.jsonl.zst"), b"").unwrap();
        let resolved = vec![crate::walker_roots::ResolvedRoot {
            path: root.clone(),
            from_archive: true,
        }];
        let groups = discover_groups(&resolved, f64::NEG_INFINITY, false);
        let key = ("slug-a".to_string(), "session-1".to_string());
        assert_eq!(groups.get(&key).map(Vec::len), Some(2));
        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn discover_groups_walks_the_parent_first_then_subagents_by_byte_order() {
        // Created in the opposite of byte order, with names whose byte order
        // differs from NTFS's case-insensitive listing order ('B' < 'a' and
        // '_' < 'a' by byte, the reverse case-insensitively). The `<sid>/`
        // directory also lists before `<sid>.jsonl` on NTFS.
        let root = tempdir_path("walk-order");
        let slug = root.join("proj");
        let subagents = slug.join("s1").join("subagents");
        fs::create_dir_all(&subagents).unwrap();
        for name in ["agent-a.jsonl", "agent-_x.jsonl", "agent-B.jsonl"] {
            fs::write(subagents.join(name), b"").unwrap();
        }
        fs::write(slug.join("s1.jsonl"), b"").unwrap();
        let resolved = [ResolvedRoot {
            path: root.clone(),
            from_archive: false,
        }];
        let groups = discover_groups(&resolved, f64::NEG_INFINITY, false);
        let _ = fs::remove_dir_all(&root);
        let names: Vec<_> = groups[&("proj".to_string(), "s1".to_string())]
            .iter()
            .map(|path| path.file_name().unwrap().to_string_lossy().into_owned())
            .collect();
        assert_eq!(
            names,
            [
                "s1.jsonl",
                "agent-B.jsonl",
                "agent-_x.jsonl",
                "agent-a.jsonl"
            ]
        );
    }

    #[test]
    fn archived_subagents_order_by_their_logical_name() {
        // Raw names order "agent-a.jsonl.jsonl" before "agent-a.jsonl.zst";
        // the logical name of the second is "agent-a.jsonl", a strict prefix
        // of the first, so it walks first.
        let root = tempdir_path("walk-order-archive");
        let subagents = root.join("proj").join("s1").join("subagents");
        fs::create_dir_all(&subagents).unwrap();
        fs::write(subagents.join("agent-a.jsonl.jsonl"), b"").unwrap();
        fs::write(subagents.join("agent-a.jsonl.zst"), b"").unwrap();
        let resolved = [ResolvedRoot {
            path: root.clone(),
            from_archive: true,
        }];
        let groups = discover_groups(&resolved, f64::NEG_INFINITY, false);
        let _ = fs::remove_dir_all(&root);
        let paths = &groups[&("proj".to_string(), "s1".to_string())];
        assert!(paths[0].ends_with("agent-a.jsonl.zst"), "{paths:?}");
        assert!(paths[1].ends_with("agent-a.jsonl.jsonl"), "{paths:?}");
    }

    #[test]
    fn discover_groups_first_root_claims_the_session_key() {
        let base = tempdir_path("session-key");
        let live = base.join("live");
        let archive_host = base.join("archive-host");
        for root in [&live, &archive_host] {
            let slug = root.join("slug-a");
            fs::create_dir_all(&slug).unwrap();
        }
        fs::write(live.join("slug-a").join("session-1.jsonl"), b"").unwrap();
        fs::write(archive_host.join("slug-a").join("session-1.jsonl.zst"), b"").unwrap();

        let resolved = vec![
            crate::walker_roots::ResolvedRoot {
                path: live.clone(),
                from_archive: false,
            },
            crate::walker_roots::ResolvedRoot {
                path: archive_host.clone(),
                from_archive: true,
            },
        ];
        let groups = discover_groups(&resolved, f64::NEG_INFINITY, false);
        let key = ("slug-a".to_string(), "session-1".to_string());
        let paths = groups.get(&key).expect("group present");
        assert_eq!(paths.len(), 1, "archive twin should be dropped: {paths:?}");
        assert!(paths[0].ends_with("session-1.jsonl"));
        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn discover_groups_ignores_unrecognized_suffixes_from_either_root_kind() {
        // The counter itself is observable only via stderr (conformance
        // asserts the text and that only archive roots emit it). Here we pin
        // the discovery result: the two odd files contribute no group whether
        // the root is live or archive-expanded, and the good file still does.
        for from_archive in [false, true] {
            let root = tempdir_path("suffix-count");
            let slug = root.join("slug-a");
            fs::create_dir_all(&slug).unwrap();
            fs::write(slug.join("session-1.jsonl"), b"").unwrap();
            fs::write(slug.join("session-2.jsonl.gz"), b"").unwrap();
            fs::write(slug.join("notes.txt"), b"").unwrap();
            let resolved = vec![crate::walker_roots::ResolvedRoot {
                path: root.clone(),
                from_archive,
            }];
            let groups = discover_groups(&resolved, f64::NEG_INFINITY, false);
            assert_eq!(groups.len(), 1);
            let _ = fs::remove_dir_all(&root);
        }
    }
}
