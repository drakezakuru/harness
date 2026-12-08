use std::collections::HashMap;
use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use tauri::Url;
use uuid::Uuid;

use crate::contract::is_uuid;
use crate::ipc::BridgeError;

const MAX_MODEL_KEY_BYTES: u64 = 16 * 1024;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelProfile {
    pub base_url: String,
    pub model: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub key_file: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fallback_base_url: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fallback_model: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fallback_key_file: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub wait_window_s: Option<f64>,
}

impl Default for ModelProfile {
    fn default() -> Self {
        Self {
            base_url: "http://127.0.0.1:12040/v1".into(),
            model: "deepseek-v4.1-flash-1017".into(),
            key_file: None,
            fallback_base_url: None,
            fallback_model: None,
            fallback_key_file: None,
            wait_window_s: None,
        }
    }
}

fn js_whitespace(c: char) -> bool {
    (c.is_whitespace() && c != '\u{0085}') || c == '\u{feff}'
}

pub fn model_target(base_url: &str, model: &str) -> Result<ModelProfile, BridgeError> {
    let model_trimmed = model.trim_matches(js_whitespace);
    if model_trimmed.is_empty() || model.encode_utf16().count() > 256 || model.chars().any(|c| c.is_ascii_control()) {
        return Err(BridgeError::invalid_request("invalid_model", "A non-empty model name is required"));
    }
    let invalid_url = || BridgeError::invalid_request(
        "invalid_model_url", "Use an HTTPS provider URL (or loopback HTTP) without credentials, query or fragment",
    );
    if base_url.encode_utf16().count() > 2048 || base_url.chars().any(|c| js_whitespace(c) || c.is_ascii_control() || "\\?#".contains(c)) {
        return Err(invalid_url());
    }
    let (scheme, rest) = base_url.split_once("://").ok_or_else(invalid_url)?;
    let authority = rest.split('/').next().unwrap_or_default();
    if !(scheme.eq_ignore_ascii_case("http") || scheme.eq_ignore_ascii_case("https")) || authority.is_empty() || authority.contains('@') {
        return Err(invalid_url());
    }
    let url = Url::parse(base_url).map_err(|_| invalid_url())?;
    let host = url.host_str().ok_or_else(invalid_url)?;
    if !url.username().is_empty() || url.password().is_some() ||
        !(url.scheme() == "https" || (url.scheme() == "http" && matches!(host, "127.0.0.1" | "[::1]" | "localhost"))) {
        return Err(invalid_url());
    }
    Ok(ModelProfile {
        base_url: url.as_str().trim_end_matches('/').into(),
        model: model_trimmed.into(),
        key_file: None,
        fallback_base_url: None,
        fallback_model: None,
        fallback_key_file: None,
        wait_window_s: None,
    })
}

pub(crate) struct VerifiedModelKey {
    pub path: PathBuf,
    pub device: u64,
    pub inode: u64,
    pub secret: String,
}

pub(crate) fn verify_model_key(input: &Path) -> Result<VerifiedModelKey, BridgeError> {
    fn open_key(input: &Path) -> Option<VerifiedModelKey> {
        let text = input.to_str()?;
        if !input.is_absolute() || text.chars().any(|c| c.is_ascii_control()) {
            return None;
        }
        // SAFETY: POSIX geteuid takes no arguments and is valid in any thread.
        let uid = unsafe { libc::geteuid() };
        let is_private = |meta: &fs::Metadata| meta.is_file() && meta.mode() & 0o7777 == 0o600 && meta.uid() == uid;
        let selected = fs::symlink_metadata(input).ok()?;
        if !is_private(&selected) {
            return None;
        }
        let path = input.canonicalize().ok()?;
        let file = OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK).open(&path).ok()?;
        let meta = file.metadata().ok()?;
        if !is_private(&meta) || meta.dev() != selected.dev() || meta.ino() != selected.ino() || meta.len() > MAX_MODEL_KEY_BYTES {
            return None;
        }
        let mut bytes = Vec::new();
        file.take(MAX_MODEL_KEY_BYTES + 1).read_to_end(&mut bytes).ok()?;
        if bytes.len() as u64 > MAX_MODEL_KEY_BYTES {
            return None;
        }
        let text = String::from_utf8_lossy(&bytes);
        let mut lines = text.lines().map(|line| line.trim_matches(js_whitespace)).filter(|line| !line.is_empty() && !line.starts_with('#'));
        let line = lines.next()?;
        let secret = line.strip_prefix("SQWIDIX_API_KEY=").or_else(|| line.strip_prefix("HARNESS_API_KEY="))?.trim_matches(js_whitespace).trim_matches(['\'', '"']);
        if lines.next().is_some() || secret.is_empty() || !secret.bytes().all(|b| (0x21..=0x7e).contains(&b)) {
            return None;
        }
        Some(VerifiedModelKey { path, device: meta.dev(), inode: meta.ino(), secret: secret.into() })
    }
    open_key(input).ok_or_else(|| BridgeError::forbidden(
        "invalid_model_key_file", "Choose a regular, owner-private 0600 file containing SQWIDIX_API_KEY=...",
    ))
}

pub(crate) fn create_private_dir(dir: &Path) -> io::Result<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
    let meta = fs::symlink_metadata(dir)?;
    // SAFETY: POSIX geteuid takes no arguments and is valid in any thread.
    if !meta.is_dir() || meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o022 != 0 {
        return Err(io::Error::new(io::ErrorKind::PermissionDenied, "unsafe desktop data directory"));
    }
    Ok(())
}

pub(crate) fn write_private_file(file: &Path, contents: &[u8]) -> io::Result<()> {
    let dir = file.parent().ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing desktop data directory"))?;
    create_private_dir(dir)?;
    let tmp = dir.join(format!(".tmp-{}", Uuid::new_v4()));
    let mut descriptor = OpenOptions::new().write(true).create_new(true).mode(0o600).open(&tmp)?;
    let result = descriptor.write_all(contents);
    drop(descriptor);
    let result = result.and_then(|()| fs::rename(&tmp, file));
    if result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result
}

pub(crate) fn write_managed_model_key(session_dir: &Path, secret: &str) -> io::Result<PathBuf> {
    create_private_dir(session_dir)?;
    let dir = session_dir.join("model-credentials");
    create_private_dir(&dir)?;
    if fs::symlink_metadata(&dir)?.mode() & 0o077 != 0 {
        return Err(io::Error::new(io::ErrorKind::PermissionDenied, "managed key directory is not private"));
    }
    let path = dir.join(format!("provider-{}.key", Uuid::new_v4()));
    let mut file = OpenOptions::new().write(true).create_new(true).mode(0o600)
        .custom_flags(libc::O_NOFOLLOW).open(&path)?;
    let result = writeln!(file, "SQWIDIX_API_KEY={secret}").and_then(|()| file.sync_all());
    if result.is_err() { let _ = fs::remove_file(&path); }
    result.map(|()| path)
}

pub(crate) fn config_bytes(workspace: Option<&Path>, session_dir: &Path, owner_api_base: &str, model: &ModelProfile) -> String {
    fn toml_string(value: &str) -> String {
        serde_json::to_string(value).expect("serialize TOML string").replace('\u{007f}', "\\u007f")
    }
    let mut body = workspace.map(|path| format!("[workspace]\nroot = {}\n\n", toml_string(&path.to_string_lossy()))).unwrap_or_default();
    body.push_str(&format!("[session]\ndir = {}\n\n[owner]\napi_base = {}\n\n[model]\nbase_url = {}\nmodel = {}\n",
        toml_string(&session_dir.to_string_lossy()), toml_string(owner_api_base), toml_string(&model.base_url), toml_string(&model.model)));
    if let Some(path) = &model.key_file {
        body.push_str(&format!("key_file = {}\n", toml_string(&path.to_string_lossy())));
    }
    if let Some(wait) = model.wait_window_s.filter(|w| w.is_finite() && *w > 0.0) {
        body.push_str(&format!("wait_window_s = {wait}\n"));
    }
    if let (Some(fb_url), Some(fb_model)) = (&model.fallback_base_url, &model.fallback_model) {
        body.push_str(&format!("\n[model.fallback]\nbase_url = {}\nmodel = {}\n",
            toml_string(fb_url), toml_string(fb_model)));
        if let Some(fb_key) = &model.fallback_key_file {
            body.push_str(&format!("key_file = {}\n", toml_string(&fb_key.to_string_lossy())));
        }
    }
    body
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FolderRecord {
    pub id: String,
    pub path: String,
    pub name: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
struct Persisted {
    #[serde(default)]
    folders: Vec<FolderRecord>,
    #[serde(default)]
    tasks: HashMap<String, String>,
    #[serde(default)]
    rollbacks: HashMap<String, Vec<String>>,
    #[serde(default, rename = "modelProfile", skip_serializing_if = "Option::is_none", deserialize_with = "read_model_profile")]
    model_profile: Option<ModelProfile>,
}

fn read_model_profile<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<ModelProfile>, D::Error> {
    let value = serde_json::Value::deserialize(d)?;
    let Ok(raw) = serde_json::from_value::<ModelProfile>(value) else { return Ok(None) };
    let Ok(mut result) = model_target(&raw.base_url, &raw.model) else { return Ok(None) };
    if let Some(key) = raw.key_file {
        if !key.is_absolute() || key.to_string_lossy().contains('\0') {
            return Ok(None);
        }
        result.key_file = Some(key);
    }
    if let (Some(fb_url), Some(fb_model)) = (raw.fallback_base_url, raw.fallback_model) {
        let Ok(fb) = model_target(&fb_url, &fb_model) else { return Ok(None) };
        result.fallback_base_url = Some(fb.base_url);
        result.fallback_model = Some(fb.model);
    }
    if let Some(fb_key) = raw.fallback_key_file {
        if !fb_key.is_absolute() || fb_key.to_string_lossy().contains('\0') {
            return Ok(None);
        }
        result.fallback_key_file = Some(fb_key);
    }
    if let Some(wait) = raw.wait_window_s {
        if wait.is_finite() && (0.0..=600.0).contains(&wait) {
            result.wait_window_s = Some(wait);
        }
    }
    Ok(Some(result))
}

pub struct ShellStore {
    file: PathBuf,
    data: Persisted,
}

impl ShellStore {
    pub fn new(file: impl Into<PathBuf>) -> Self {
        let file = file.into();
        let data = Self::read_json(&file);
        Self { file, data }
    }

    fn read_json(path: &Path) -> Persisted {
        let Ok(raw_str) = fs::read_to_string(path) else {
            return Persisted::default();
        };
        let Ok(raw) = serde_json::from_str::<Persisted>(&raw_str) else {
            return Persisted::default();
        };
        let folders: Vec<FolderRecord> = raw
            .folders
            .into_iter()
            .filter(|f| is_uuid(&f.id) && !f.path.is_empty())
            .collect();
        let tasks = raw
            .tasks
            .into_iter()
            .filter(|(k, v)| is_uuid(k) && folders.iter().any(|f| &f.id == v))
            .collect();
        let rollbacks = raw
            .rollbacks
            .into_iter()
            .filter(|(k, _)| folders.iter().any(|f| k.starts_with(&format!("{}/", f.id))))
            .collect();
        Persisted {
            folders,
            tasks,
            rollbacks,
            model_profile: raw.model_profile,
        }
    }

    fn save(&self) {
        if let Ok(json) = serde_json::to_vec(&self.data) {
            let _ = write_private_file(&self.file, &json);
        }
    }

    pub fn model_profile(&self) -> ModelProfile {
        self.data.model_profile.clone().unwrap_or_default()
    }

    pub fn has_saved_model_profile(&self) -> bool {
        self.data.model_profile.is_some()
    }

    pub fn save_model_profile(&mut self, profile: ModelProfile) -> io::Result<()> {
        let mut next = self.data.clone();
        next.model_profile = Some(profile);
        write_private_file(&self.file, &serde_json::to_vec(&next)?)?;
        self.data = next;
        Ok(())
    }

    pub fn folders(&self) -> Vec<FolderRecord> {
        self.data.folders.clone()
    }

    pub fn folder(&self, id: &str) -> Option<FolderRecord> {
        self.data.folders.iter().find(|f| f.id == id).cloned()
    }

    pub fn add_folder(&mut self, path: String, name: String) -> FolderRecord {
        if let Some(existing) = self.data.folders.iter().find(|f| f.path == path) {
            return existing.clone();
        }
        let record = FolderRecord {
            id: Uuid::new_v4().to_string(),
            path,
            name,
        };
        self.data.folders.push(record.clone());
        self.save();
        record
    }

    pub fn remove_folder(&mut self, id: &str) -> bool {
        let before = self.data.folders.len();
        self.data.folders.retain(|f| f.id != id);
        self.data.tasks.retain(|_, f| f != id);
        let prefix = format!("{id}/");
        self.data.rollbacks.retain(|k, _| !k.starts_with(&prefix));
        if self.data.folders.len() == before {
            return false;
        }
        self.save();
        true
    }

    pub fn bind_task(&mut self, task_id: &str, folder_id: &str) {
        if self.data.tasks.get(task_id).map(String::as_str) == Some(folder_id) {
            return;
        }
        self.data
            .tasks
            .insert(task_id.to_string(), folder_id.to_string());
        self.save();
    }

    pub fn add_rollback(&mut self, folder_id: &str, staging_id: &str, rollback_id: &str) {
        let key = format!("{folder_id}/{staging_id}");
        let list = self.data.rollbacks.entry(key).or_default();
        if list.iter().any(|x| x == rollback_id) {
            return;
        }
        list.push(rollback_id.to_string());
        if list.len() > 50 {
            let drain = list.len() - 50;
            list.drain(0..drain);
        }
        self.save();
    }

    pub fn has_rollback(&self, folder_id: &str, staging_id: &str, rollback_id: &str) -> bool {
        let key = format!("{folder_id}/{staging_id}");
        self.data
            .rollbacks
            .get(&key)
            .map(|list| list.iter().any(|x| x == rollback_id))
            .unwrap_or(false)
    }

    pub fn folder_of_task(&self, task_id: &str) -> Option<String> {
        self.data.tasks.get(task_id).cloned()
    }
}

pub fn clear_task_cursor(session_dir: &Path, task_id: &str) -> bool {
    if !is_uuid(task_id) {
        return false;
    }
    let file = session_dir.join("server-tasks").join(format!("{task_id}.json"));
    let Ok(raw) = fs::read_to_string(&file) else {
        return false;
    };
    let Ok(mut data) = serde_json::from_str::<serde_json::Map<String, serde_json::Value>>(&raw) else {
        return false;
    };
    match data.get("cursor") {
        Some(v) if !v.is_null() => {}
        _ => return false,
    }
    data.insert("cursor".to_string(), serde_json::Value::Null);
    serde_json::to_vec(&data).is_ok_and(|json| write_private_file(&file, &json).is_ok())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn persists_and_removes_folders() {
        let tmp = std::env::temp_dir().join(format!("harness-store-{}", Uuid::new_v4()));
        let file = tmp.join("shell.json");
        let mut store = ShellStore::new(&file);
        let rec = store.add_folder("/tmp/proj".into(), "proj".into());
        assert_eq!(store.folders().len(), 1);
        store.add_rollback(&rec.id, "s1", "rb1");
        assert!(store.has_rollback(&rec.id, "s1", "rb1"));

        let mut reloaded = ShellStore::new(&file);
        assert_eq!(reloaded.folders().len(), 1);
        assert!(reloaded.remove_folder(&rec.id));
        assert!(reloaded.folders().is_empty());
        let _ = fs::remove_dir_all(&tmp);
    }

    // WS2/WS3: 0.0.2-0.0.4 shells must keep loading, and a saved profile beats the default.
    #[test]
    fn keeps_legacy_profile_with_extra_fields() {
        let tmp = std::env::temp_dir().join(format!("harness-store-legacy-{}", Uuid::new_v4()));
        fs::DirBuilder::new().recursive(true).mode(0o700).create(&tmp).unwrap();
        let file = tmp.join("shell.json");
        let legacy = r#"{"folders":[],"tasks":{},"rollbacks":{},"modelProfile":{"baseUrl":"https://legacy.example/v1","model":"legacy-large","keyFile":"/home/user/.config/sqwidix/provider.key","temperature":0.2}}"#;
        write_private_file(&file, legacy.as_bytes()).unwrap();
        let store = ShellStore::new(&file);
        assert!(store.has_saved_model_profile());
        let profile = store.model_profile();
        assert_eq!(profile.base_url, "https://legacy.example/v1");
        assert_eq!(profile.model, "legacy-large");
        assert_eq!(profile.key_file.as_deref(), Some(std::path::Path::new("/home/user/.config/sqwidix/provider.key")));
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn defaults_apply_only_without_a_saved_profile() {
        let tmp = std::env::temp_dir().join(format!("harness-store-default-{}", Uuid::new_v4()));
        fs::DirBuilder::new().recursive(true).mode(0o700).create(&tmp).unwrap();
        let file = tmp.join("shell.json");
        write_private_file(&file, br#"{"folders":[],"tasks":{},"rollbacks":{}}"#).unwrap();
        let store = ShellStore::new(&file);
        assert!(!store.has_saved_model_profile());
        let default = store.model_profile();
        assert_eq!(default.base_url, "http://127.0.0.1:12040/v1");
        assert_eq!(default.model, "deepseek-v4.1-flash-1017");
        assert!(default.key_file.is_none());
        let _ = fs::remove_dir_all(&tmp);
    }
}
