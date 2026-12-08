use super::*;
use crate::store::write_private_file;
use serde_json::json;

struct Scratch(PathBuf);
impl Scratch {
    fn new() -> Self {
        let dir = std::env::temp_dir().join(format!("sqwidix-native-test-{}", Uuid::new_v4()));
        create_private_dir(&dir).unwrap();
        Self(dir)
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn fixture(dir: &Path, confirm: Option<ConfirmFn>, key_picker: Option<FolderPickerFn>) -> Arc<LocalFolderBridge> {
    LocalFolderBridge::with_native_handlers(BridgeOptions {
        cli: "/not-an-executable".into(), session_dir: dir.join("sessions"),
        owner_api_base: "https://owner.example.invalid".into(), store_file: dir.join("shell.json"),
        key_file: None, known_hosts: None, version: "0.0.4-test".into(),
        picker: Arc::new(|| Box::pin(async { None })), emit: None,
    }, confirm, None, key_picker)
}

#[tokio::test]
async fn model_save_requires_native_consent_without_key_and_persists_exact_config() {
    let scratch = Scratch::new();
    let request = json!({ "type": "invoke", "op": "model.save", "params": { "baseUrl": "https://Example.INVALID/v1/", "model": " fixture-model " } });
    assert_eq!(fixture(&scratch.0, None, None).rpc(request.clone()).await["error"]["code"], "confirmation_required");
    assert!(!scratch.0.join("shell.json").exists());

    let confirm: ConfirmFn = Arc::new(|op, summary| {
        assert_eq!(op, "model.save");
        assert!(summary.contains("https://example.invalid/v1") && summary.contains("fixture-model"));
        Box::pin(async { true })
    });
    let bridge = fixture(&scratch.0, Some(confirm), None);
    let saved = bridge.rpc(request).await;
    assert_eq!(saved["data"]["frames"][0], json!({ "type":"model.save", "baseUrl":"https://example.invalid/v1", "model":"fixture-model", "configured":true, "hasKeyFile":false, "hasFallbackKeyFile":false, "keyFileName":null }));
    let sessions = scratch.0.join("sessions");
    let expected = format!("[session]\ndir = {}\n\n[owner]\napi_base = \"https://owner.example.invalid\"\n\n[model]\nbase_url = \"https://example.invalid/v1\"\nmodel = \"fixture-model\"\n", serde_json::to_string(&sessions).unwrap());
    let config = sessions.join("desktop.toml");
    assert_eq!(fs::read(&config).unwrap(), expected.as_bytes());
    assert_eq!(fs::metadata(config).unwrap().permissions().mode() & 0o777, 0o600);
    let reload = fixture(&scratch.0, None, None);
    let get = reload.rpc(json!({ "type":"invoke", "op":"model.get" })).await;
    assert_eq!(get["data"]["frames"][0]["model"], "fixture-model");
}

#[tokio::test]
async fn staged_key_is_private_and_only_written_after_native_consent() {
    let scratch = Scratch::new();
    let secret = ["native", "fixture", "credential"].join("-");
    let decisions = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let confirm: ConfirmFn = Arc::new(move |_, summary| {
        assert!(summary.contains("entered API key"));
        let allowed = decisions.fetch_add(1, std::sync::atomic::Ordering::SeqCst) == 1;
        Box::pin(async move { allowed })
    });
    let bridge = fixture(&scratch.0, Some(confirm), None);
    let staged = bridge.rpc(json!({"type":"invoke", "op":"model.stageKey", "params":{"modelKeyInput":secret}})).await;
    assert_eq!(staged["ok"], true, "native host should stage the key");
    assert!(!staged.to_string().contains(&secret));
    let dir = scratch.0.join("sessions/model-credentials");
    assert!(!dir.exists());
    let request = json!({"type":"invoke", "op":"model.save", "params":{
        "baseUrl":"https://fixture.example/v1", "model":"fixture-model", "modelKeyId":staged["data"]["frames"][0]["modelKeyId"]
    }});
    assert_eq!(bridge.rpc(request.clone()).await["error"]["code"], "confirmation_required");
    assert!(!dir.exists());
    let saved = bridge.rpc(request).await;
    assert_eq!(saved["data"]["frames"][0]["hasKeyFile"], true);
    assert!(saved["data"]["frames"][0]["keyFileName"].is_null());
    let file = fs::read_dir(dir).unwrap().next().unwrap().unwrap().path();
    assert_eq!(fs::metadata(&file).unwrap().permissions().mode() & 0o777, 0o600);
    assert!(fs::read_to_string(file).unwrap().contains(&secret));
    assert!(!fs::read_to_string(scratch.0.join("shell.json")).unwrap().contains(&secret));
}

#[tokio::test]
async fn native_key_picker_returns_opaque_id_and_detects_inode_replacement() {
    let scratch = Scratch::new();
    let path = scratch.0.join("model-fixture.key");
    let key_fixture = include_bytes!("../../tests/fixtures/model-key-placeholder.txt");
    write_private_file(&path, key_fixture).unwrap();
    let picker: FolderPickerFn = Arc::new({
        let path = path.clone();
        move || { let path = path.clone(); Box::pin(async move { path.into_os_string().into_string().ok() }) }
    });
    let confirm: ConfirmFn = Arc::new(|_, _| Box::pin(async { true }));
    let bridge = fixture(&scratch.0, Some(confirm), Some(picker));
    let picked = bridge.rpc(json!({ "type":"invoke", "op":"model.pickKey" })).await;
    let pick = &picked["data"]["frames"][0];
    assert_eq!(pick["keyFileName"], "model-fixture.key");
    assert!(Uuid::parse_str(pick["modelKeyId"].as_str().unwrap()).is_ok());
    assert!(!picked.to_string().contains(path.to_str().unwrap()));

    write_private_file(&path, key_fixture).unwrap(); // Atomic rename changes the inode.
    let save = bridge.rpc(json!({ "type":"invoke", "op":"model.save", "params": {
        "baseUrl":"https://fixture.example.invalid/v1", "model":"fixture-model", "modelKeyId":pick["modelKeyId"]
    }})).await;
    assert_eq!(save["error"]["code"], "model_key_file_changed");
}

#[tokio::test]
async fn diagnostics_writes_private_report_after_single_use_confirmation() {
    let scratch = Scratch::new();
    let confirm: ConfirmFn = Arc::new(|_, _| Box::pin(async { true }));
    let bridge = fixture(&scratch.0, Some(confirm), None);
    let consent = bridge.rpc(json!({ "type":"confirm.request", "op":"diagnostics.bundle" })).await;
    let invoke = json!({ "type":"invoke", "op":"diagnostics.bundle", "confirmationId":consent["data"]["confirmationId"] });
    let result = bridge.rpc(invoke.clone()).await;
    let frame = &result["data"]["frames"][0];
    assert_eq!(frame["redacted"], true);
    assert!(frame.get("path").is_none());
    let report = scratch.0.join("sessions").join("diagnostics").join(format!("{}.json", frame["id"].as_str().unwrap()));
    let bytes = fs::read(&report).unwrap();
    assert_eq!(frame["sizeBytes"], bytes.len());
    assert_eq!(fs::metadata(report).unwrap().permissions().mode() & 0o777, 0o600);
    let contents: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(contents["cycles"], json!([]));
    assert_eq!(contents["provider_messages"], json!([]));
    assert_eq!(bridge.rpc(invoke).await["error"]["code"], "confirmation_invalid");
}

#[test]
fn rollback_conflicts_require_a_fresh_preview_with_the_exact_path() {
    let fixture: Value = serde_json::from_str(include_str!("../../tests/fixtures/bridge-cases.json")).unwrap();
    let find_frame = |frame: &Value| {
        frame["type"] == "cycle.rollbackPreview" && frame["entries"].as_array().is_some()
    };
    fn find(v: &Value, meets: &dyn Fn(&Value) -> bool) -> Option<Value> {
        if meets(v) { return Some(v.clone()); }
        if let Some(object) = v.as_object() { return object.values().find_map(|v| find(v, meets)); }
        v.as_array()?.iter().find_map(|v| find(v, meets))
    }
    let frame = find(&fixture, &find_frame).expect("shared positive rollback fixture");
    let hashes = rollback_hashes(&[frame]).unwrap();
    let action = json!({ "notes.txt": "revert_agent" });
    let resolutions = action.as_object().unwrap();
    let mut preview = RollbackPreview { hashes, expires_at: Instant::now() + Duration::from_secs(1),
        public_id: Uuid::new_v4().to_string(), proof: "a".repeat(64), paths: vec!["notes.txt".into()] };
    let selected = Map::from_iter([("previewToken".into(), json!(preview.public_id))]);
    assert!(checked_preview(Some(&preview), &selected).is_ok());
    assert!(checked_preview(Some(&preview), &Map::new()).is_err());
    assert_eq!(rollback_expected(resolutions, Some(&preview)).unwrap()["notes.txt"], Value::Null);
    assert_eq!(rollback_expected(resolutions, None).unwrap_err().code, "rollback_preview_required");
    preview.expires_at = Instant::now() - Duration::from_secs(1);
    assert_eq!(rollback_expected(resolutions, Some(&preview)).unwrap_err().code, "rollback_preview_required");
}
