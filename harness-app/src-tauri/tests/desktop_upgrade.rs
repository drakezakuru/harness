#![cfg(unix)]

#[path = "../src/desktop_data.rs"]
mod desktop_data;

use std::fs;
use std::os::unix::fs::{symlink, DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::io::Write;
use std::path::PathBuf;

use harness_desktop_lib::store::ShellStore;
use serde_json::{json, Value};
use uuid::Uuid;

struct Fixture(PathBuf);

impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("sqwidix-tauri-upgrade-{}", Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }

    fn current(&self) -> PathBuf {
        self.0.join("com.drakuru.sqwidix")
    }

    fn legacy(&self) -> PathBuf {
        self.0.join("com.drakuru.harness-desktop")
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn private_file(path: &std::path::Path, contents: &[u8]) {
    fs::OpenOptions::new().create_new(true).write(true).mode(0o600).open(path).unwrap().write_all(contents).unwrap();
}

#[test]
fn tauri_upgrade_preserves_app_data_and_model_profile_on_save() {
    let fixture = Fixture::new();
    let current = fixture.current();
    let legacy = fixture.legacy();
    let shell = legacy.join("shell.json");
    let checkpoint = legacy.join("sessions/fixture-session/checkpoint.json");
    let folder_id = "11111111-1111-4111-8111-111111111111";
    let profile = json!({ "model": "fixture-model", "baseUrl": "https://fixture.invalid/v1" });
    let initial = json!({ "folders": [{ "id": folder_id, "path": fixture.0.join("project"), "name": "Legacy project" }], "modelProfile": profile });
    fs::DirBuilder::new().recursive(true).mode(0o700).create(checkpoint.parent().unwrap()).unwrap();
    fs::DirBuilder::new().recursive(true).mode(0o700).create(current.join("webkit-cache")).unwrap();
    private_file(&shell, initial.to_string().as_bytes());
    private_file(&checkpoint, b"{\"step\":3}");
    assert_eq!(desktop_data::prepare_data_dir(&current).unwrap(), legacy);
    let mut store = ShellStore::new(&shell);
    assert_eq!(store.folders()[0].id, folder_id);
    assert_eq!(store.folders()[0].name, "Legacy project");
    store.add_folder("/another-example-project".into(), "Added after upgrade".into());
    let persisted: Value = serde_json::from_slice(&fs::read(&shell).unwrap()).unwrap();
    assert_eq!(persisted["modelProfile"], profile);
    assert_eq!(persisted["folders"].as_array().unwrap().len(), 2);
    assert_eq!(fs::read(&checkpoint).unwrap(), b"{\"step\":3}");
    assert_eq!(desktop_data::prepare_data_dir(&current).unwrap(), legacy);
    assert!(!current.join("shell.json").exists());

    private_file(&current.join("shell.json"), b"{\"folders\":[]}");
    assert_eq!(desktop_data::prepare_data_dir(&current).unwrap(), current);
    assert_eq!(fs::read(current.join("shell.json")).unwrap(), b"{\"folders\":[]}");
}

#[test]
fn fresh_tauri_data_uses_the_new_identifier() {
    let fixture = Fixture::new();
    let current = fixture.current();
    assert_eq!(desktop_data::prepare_data_dir(&current).unwrap(), current);
    assert_eq!(fs::metadata(current).unwrap().permissions().mode() & 0o777, 0o700);
}

#[test]
fn tauri_upgrade_rejects_unsafe_roots_and_session_entries() {
    for kind in ["profile symlink", "current symlink", "session symlink", "hardlink", "writable profile", "writable session file"] {
        let fixture = Fixture::new();
        let current = fixture.current();
        let legacy = fixture.legacy();
        let outside = fixture.0.join("outside");
        let sentinel = outside.join("sentinel");
        fs::create_dir(&outside).unwrap();
        fs::write(&sentinel, b"untouched").unwrap();
        let sessions = legacy.join("sessions");
        match kind {
            "current symlink" => symlink(outside, &current).unwrap(),
            "profile symlink" => symlink(outside, &legacy).unwrap(),
            _ => {
                fs::create_dir_all(&sessions).unwrap();
                let checkpoint = sessions.join("checkpoint.json");
                match kind {
                    "session symlink" => symlink(&sentinel, &checkpoint).unwrap(),
                    "hardlink" => fs::hard_link(&sentinel, &checkpoint).unwrap(),
                    "writable profile" => fs::set_permissions(&legacy, fs::Permissions::from_mode(0o777)).unwrap(),
                    "writable session file" => {
                        fs::write(&checkpoint, b"fixture").unwrap();
                        fs::set_permissions(checkpoint, fs::Permissions::from_mode(0o666)).unwrap();
                    }
                    _ => unreachable!(),
                }
            }
        }
        assert_eq!(desktop_data::prepare_data_dir(&current).unwrap_err().kind(), std::io::ErrorKind::PermissionDenied, "{kind}");
        assert_eq!(fs::read(sentinel).unwrap(), b"untouched");
    }
}
