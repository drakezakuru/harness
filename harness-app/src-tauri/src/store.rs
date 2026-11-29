use std::collections::HashMap;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::contract::is_uuid;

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
        }
    }

    fn save(&self) {
        if let Some(dir) = self.file.parent() {
            let _ = fs::create_dir_all(dir);
            let _ = fs::set_permissions(dir, fs::Permissions::from_mode(0o700));
            let tmp = dir.join(format!(".tmp-{}", Uuid::new_v4()));
            if let Ok(json) = serde_json::to_string(&self.data) {
                if fs::write(&tmp, json).is_ok() {
                    let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
                    let _ = fs::rename(&tmp, &self.file);
                }
            }
        }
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
    if let Some(dir) = file.parent() {
        let tmp = dir.join(format!(".tmp-{}", Uuid::new_v4()));
        if let Ok(json) = serde_json::to_string(&data) {
            if fs::write(&tmp, json).is_ok() {
                let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600));
                if fs::rename(&tmp, &file).is_ok() {
                    return true;
                }
            }
        }
    }
    false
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
}
