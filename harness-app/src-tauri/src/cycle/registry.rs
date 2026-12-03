use std::collections::VecDeque;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use crate::contract::{is_cycle_id, is_uuid};
use super::{grants::epoch_ms, normalizer::terminal};

const DISK_BYTES: usize = 512 * 1024;
const HISTORY_LIMIT: usize = 40;
const PROJECT_LIMIT: usize = 256;

fn read_bounded(dir: &Path, name: &str) -> Option<Vec<u8>> {
    let path = dir.join(name);
    if !fs::symlink_metadata(&path).ok()?.is_file() { return None; }
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    let file = options.open(path).ok()?;
    let metadata = file.metadata().ok()?;
    if !metadata.is_file() || metadata.len() > DISK_BYTES as u64 { return None; }
    let mut bytes = Vec::new();
    file.take((DISK_BYTES + 1) as u64).read_to_end(&mut bytes).ok()?;
    (bytes.len() <= DISK_BYTES).then_some(bytes)
}

fn save_atomic(dir: &Path, name: &str, bytes: &[u8]) -> std::io::Result<()> {
    fs::create_dir_all(dir)?;
    let temp = dir.join(format!(".cycle-{}", Uuid::new_v4()));
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(&temp)?;
    let result = (|| {
        file.write_all(bytes)?;
        file.sync_all()?;
        drop(file);
        fs::rename(&temp, dir.join(name))?;
        #[cfg(unix)]
        File::open(dir)?.sync_all()?;
        Ok(())
    })();
    if result.is_err() { let _ = fs::remove_file(temp); }
    result
}

pub(super) fn valid_session(value: &Value) -> bool {
    value.as_str().is_some_and(|s| {
        s.len() <= 100 && s.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
            && s.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b'-'))
    })
}

fn valid_token(value: &str) -> bool {
    value.strip_prefix("sha256:").is_some_and(|s| (16..=64).contains(&s.len())
        && s.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f')))
}

fn valid_history(row: &Value) -> bool {
    row.is_object() && row["cycle"].as_str().is_some_and(is_cycle_id)
        && row["folderId"].as_str().is_some_and(is_uuid)
        && row["folderToken"].as_str().is_some_and(valid_token)
        && row["state"].as_str().is_some_and(terminal) && valid_session(&row["session"])
}

pub(super) struct History {
    dir: PathBuf,
    entries: VecDeque<Value>, // same oldest-first disk format as Electron
}

impl History {
    pub(super) fn new(dir: PathBuf) -> Self {
        let rows = read_bounded(&dir, "desktop-closed-cycles.json")
            .and_then(|raw| serde_json::from_slice::<Vec<Value>>(&raw).ok()).unwrap_or_default();
        let mut entries = VecDeque::new();
        for row in rows.into_iter().filter(valid_history) {
            entries.retain(|other: &Value| other["cycle"] != row["cycle"]);
            entries.push_back(row);
            if entries.len() > HISTORY_LIMIT { entries.pop_front(); }
        }
        Self { dir, entries }
    }
    pub(super) fn get(&self, id: &str) -> Option<&Value> {
        self.entries.iter().find(|row| row["cycle"] == id)
    }
    pub(super) fn newest(&self) -> impl Iterator<Item = &Value> { self.entries.iter().rev() }

    pub(super) fn remember(&mut self, mut row: Value) {
        if !valid_history(&row) { return; }
        // Ownership/session and recovery fields must survive even when findings are large.
        row["findings"] = Value::Null;
        self.entries.retain(|other| other["cycle"] != row["cycle"]);
        self.entries.push_back(row);
        while self.entries.len() > HISTORY_LIMIT { self.entries.pop_front(); }
        while let Ok(bytes) = serde_json::to_vec(&self.entries) {
            if bytes.len() <= DISK_BYTES {
                let _ = save_atomic(&self.dir, "desktop-closed-cycles.json", &bytes);
                return;
            }
            self.entries.pop_front();
        }
    }
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct ProjectGrant { folder_token: String, action: String, expires_at: u64 }

pub(super) struct ProjectGrants { dir: PathBuf, grants: Vec<ProjectGrant> }

impl ProjectGrants {
    pub(super) fn new(dir: PathBuf) -> Self {
        let rows = read_bounded(&dir, "project-permissions.json")
            .and_then(|raw| serde_json::from_slice::<Vec<ProjectGrant>>(&raw).ok()).unwrap_or_default();
        let now = epoch_ms();
        let grants = rows.into_iter().filter(|g| valid_token(&g.folder_token)
            && g.expires_at > now && !g.action.is_empty() && g.action.len() <= 1024)
            .take(PROJECT_LIMIT).collect();
        Self { dir, grants }
    }
    pub(super) fn allows(&self, token: &str, action: &str) -> bool {
        self.grants.iter().any(|g| g.expires_at > epoch_ms() && g.folder_token == token && g.action == action)
    }
    pub(super) fn grant(&mut self, token: &str, action: &str) {
        let now = epoch_ms();
        self.grants.retain(|g| g.expires_at > now && (g.folder_token != token || g.action != action));
        if self.grants.len() >= PROJECT_LIMIT { self.grants.remove(0); }
        self.grants.push(ProjectGrant { folder_token: token.into(), action: action.into(), expires_at: now + super::grants::PROJECT_TTL_MS });
        if let Ok(bytes) = serde_json::to_vec(&self.grants) {
            let _ = save_atomic(&self.dir, "project-permissions.json", &bytes);
        }
    }
}
