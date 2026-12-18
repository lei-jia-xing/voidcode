//! Bounded observations of regular files under the writable roots.

use crate::protocol::{ChangeKind, ObservedChange, MAX_OBSERVED_CHANGES};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

const MAX_ENTRIES: usize = 200_000;
const ALWAYS_HASH_BYTES: u64 = 1024 * 1024;

struct Entry {
    size: u64,
    modified: Option<SystemTime>,
    hash: Option<String>,
}

impl Entry {
    fn changed(&self, later: &Self) -> bool {
        match (&self.hash, &later.hash) {
            (Some(a), Some(b)) => a != b,
            _ => self.size != later.size || self.modified != later.modified,
        }
    }
}

#[derive(Default)]
pub struct Snapshot {
    entries: BTreeMap<PathBuf, Entry>,
    incomplete: bool,
}

fn file_hash(path: &Path) -> Option<String> {
    let mut file = fs::File::open(path).ok()?;
    let mut hasher = Sha256::new();
    std::io::copy(&mut file, &mut hasher).ok()?;
    Some(format!("{:x}", hasher.finalize()))
}

impl Snapshot {
    pub fn capture(roots: &[PathBuf], scratch: &Path) -> Self {
        Self::scan(roots, scratch, MAX_ENTRIES)
    }

    fn scan(roots: &[PathBuf], scratch: &Path, limit: usize) -> Self {
        let mut snapshot = Self::default();
        let mut pending = roots.to_vec();
        while let Some(path) = pending.pop() {
            if path == scratch {
                continue;
            }
            let Ok(meta) = fs::symlink_metadata(&path) else {
                snapshot.incomplete = true;
                continue;
            };
            if meta.is_dir() {
                let Ok(items) = fs::read_dir(path) else {
                    snapshot.incomplete = true;
                    continue;
                };
                for item in items {
                    if pending.len() + snapshot.entries.len() >= limit {
                        snapshot.incomplete = true;
                        break;
                    }
                    match item {
                        Ok(entry) => pending.push(entry.path()),
                        Err(_) => snapshot.incomplete = true,
                    }
                }
            } else if meta.is_file() {
                if snapshot.entries.len() >= limit {
                    snapshot.incomplete = true;
                    break;
                }
                let size = meta.len();
                let modified = meta.modified().ok();
                let hash = if size <= ALWAYS_HASH_BYTES {
                    let digest = file_hash(&path);
                    snapshot.incomplete |= digest.is_none();
                    digest
                } else {
                    snapshot.incomplete |= modified.is_none();
                    None
                };
                snapshot.entries.insert(
                    path,
                    Entry {
                        size,
                        modified,
                        hash,
                    },
                );
            }
        }
        snapshot
    }

    /// A missing path only proves a create/delete when the other scan was complete.
    pub fn diff(before: Snapshot, after: Snapshot) -> (Vec<ObservedChange>, bool) {
        let mut changes = BTreeMap::new();
        let mut deleted = HashMap::new();
        let mut created = HashMap::new();
        for (path, entry) in &before.entries {
            if !after.incomplete && !after.entries.contains_key(path) {
                record_unique(&mut deleted, entry, path);
                changes.insert(path, (ChangeKind::Delete, entry, None));
            }
        }
        for (path, entry) in &after.entries {
            let operation = match before.entries.get(path) {
                Some(old) if old.changed(entry) => ChangeKind::Update,
                None if !before.incomplete => {
                    record_unique(&mut created, entry, path);
                    ChangeKind::Create
                }
                _ => continue,
            };
            changes.insert(path, (operation, entry, None));
        }
        for (hash, source) in deleted {
            if let (Some(old), Some(Some(new))) = (source, created.get(hash)) {
                changes.remove(old);
                changes.insert(new, (ChangeKind::Move, &after.entries[*new], Some(old)));
            }
        }
        let truncated =
            before.incomplete || after.incomplete || changes.len() > MAX_OBSERVED_CHANGES;
        let report = changes
            .into_iter()
            .take(MAX_OBSERVED_CHANGES)
            .map(|(path, (operation, entry, old))| ObservedChange {
                path: path.to_string_lossy().into_owned(),
                operation,
                old_path: old.map(|p| p.to_string_lossy().into_owned()),
                content_hash: entry.hash.clone().or_else(|| {
                    if operation == ChangeKind::Delete {
                        None
                    } else {
                        file_hash(path)
                    }
                }),
                scratch: false,
            })
            .collect();
        (report, truncated)
    }
}

// Only a unique removed file and a unique created file can form a move.
fn record_unique<'a>(
    index: &mut HashMap<&'a str, Option<&'a PathBuf>>,
    entry: &'a Entry,
    path: &'a PathBuf,
) {
    if let Some(hash) = entry.hash.as_deref() {
        index
            .entry(hash)
            .and_modify(|p| *p = None)
            .or_insert(Some(path));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn snapshot(files: &[(&str, &str)]) -> Snapshot {
        Snapshot {
            entries: files
                .iter()
                .map(|(path, hash)| {
                    (
                        PathBuf::from(path),
                        Entry {
                            size: 10,
                            modified: Some(SystemTime::UNIX_EPOCH),
                            hash: Some(hash.to_string()),
                        },
                    )
                })
                .collect(),
            incomplete: false,
        }
    }

    #[test]
    fn content_changes_win_over_matching_size_and_timestamp() {
        let before = snapshot(&[("same", "a"), ("edited", "b")]);
        let after = snapshot(&[("same", "a"), ("edited", "c")]);
        let (changes, partial) = Snapshot::diff(before, after);
        assert!(!partial);
        assert_eq!(changes.len(), 1);
        assert_eq!(changes[0].path, "edited");
        assert_eq!(changes[0].operation, ChangeKind::Update);
        assert_eq!(changes[0].content_hash.as_deref(), Some("c"));
    }

    #[test]
    fn incomplete_scans_cannot_prove_path_absence() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
        let capped = || Snapshot::scan(std::slice::from_ref(&root), Path::new(""), 1);
        let full = || Snapshot::capture(std::slice::from_ref(&root), Path::new(""));
        assert_eq!(capped().entries.len(), 1);
        for (before, after) in [(full(), capped()), (capped(), full())] {
            let (changes, partial) = Snapshot::diff(before, after);
            assert!(partial);
            assert!(changes.is_empty());
        }
    }

    #[test]
    fn moves_require_a_unique_source_and_destination() {
        let before = snapshot(&[("source", "unique"), ("old", "shared")]);
        let after = snapshot(&[("new", "unique"), ("a", "shared"), ("b", "shared")]);
        let (changes, partial) = Snapshot::diff(before, after);
        assert!(!partial);
        assert_eq!(changes.len(), 4);
        assert_eq!(changes[0].operation, ChangeKind::Create);
        assert_eq!(changes[1].operation, ChangeKind::Create);
        assert_eq!(changes[2].operation, ChangeKind::Move);
        assert_eq!(changes[2].old_path.as_deref(), Some("source"));
        assert_eq!(changes[3].operation, ChangeKind::Delete);
    }

    #[test]
    fn report_is_bounded_and_sorted() {
        let mut before = Snapshot::default();
        for n in 0..=MAX_OBSERVED_CHANGES {
            before.entries.insert(
                PathBuf::from(format!("file-{n:04}")),
                Entry {
                    size: 0,
                    modified: None,
                    hash: None,
                },
            );
        }
        let (changes, partial) = Snapshot::diff(before, Snapshot::default());
        assert!(partial);
        assert_eq!(changes.len(), MAX_OBSERVED_CHANGES);
        assert_eq!(changes[0].path, "file-0000");
        assert!(changes.windows(2).all(|pair| pair[0].path < pair[1].path));
    }
}
