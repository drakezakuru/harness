//! Host parity through the real RPC bridge, using the same corpus as Electron.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};

use harness_desktop_lib::bridge::{BridgeOptions, LocalFolderBridge};
use harness_desktop_lib::contract::{get_contract, safe_rel_path};
use harness_desktop_lib::ipc::{EVENT_CHANNEL, RPC_CHANNEL};

fn fixtures_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("..")
        .join("tests")
        .join("fixtures")
}

#[tokio::test]
async fn shared_bridge_cases_corpus_parity() {
    let corpus: Value = serde_json::from_str(
        &fs::read_to_string(fixtures_dir().join("bridge-cases.json")).expect("bridge-cases.json"),
    )
    .expect("valid json");

    let tmp = std::env::temp_dir().join(format!("tauri-parity-{}", uuid::Uuid::new_v4()));
    let work = tmp.join("work");
    fs::create_dir_all(&work).unwrap();
    let bridge = LocalFolderBridge::new(BridgeOptions {
        cli: "/bin/false".into(),
        session_dir: tmp.join("sessions"),
        owner_api_base: "https://owner.invalid".into(),
        store_file: tmp.join("shell.json"),
        key_file: None,
        known_hosts: None,
        version: "0.1.0".into(),
        picker: Arc::new(move || {
            let p = work.to_string_lossy().into_owned();
            Box::pin(async move { Some(p) })
        }),
        emit: None,
    });

    for case in corpus["cases"].as_array().unwrap() {
        let req = case["request"].clone();
        let res = bridge.rpc(req).await;
        assert_eq!(res["ok"], false, "case {} should fail", case["id"]);
        assert_eq!(res["error"]["category"], case["expect"]["category"], "case {}", case["id"]);
        assert_eq!(res["error"]["code"], case["expect"]["code"], "case {}", case["id"]);
    }
    let _ = fs::remove_dir_all(&tmp);
}

fn expanded(input: &Value, vars: &BTreeMap<String, Value>) -> Value {
    match input {
        Value::String(s) => {
            if let Some(key) = s.strip_prefix('@').and_then(|s| s.strip_suffix('@')) {
                if let Some(value) = vars.get(key) { return value.clone(); }
            }
            Value::String(vars.iter().fold(s.clone(), |s, (k, v)| {
                if let Some(v) = v.as_str() { s.replace(&format!("@{k}@"), v) } else { s }
            }))
        }
        Value::Array(items) => Value::Array(items.iter().map(|v| expanded(v, vars)).collect()),
        Value::Object(items) => Value::Object(items.iter().map(|(k, v)| (k.clone(), expanded(v, vars))).collect()),
        _ => input.clone(),
    }
}

fn receipts(root: &std::path::Path, file: &str) -> Vec<Value> {
    fs::read_to_string(root.join(file)).unwrap_or_default().lines().map(|line| serde_json::from_str(line).unwrap()).collect()
}

#[tokio::test]
async fn each_host_operation_has_a_successful_behavioral_case() {
    let corpus: Value = serde_json::from_str(include_str!("../../tests/fixtures/bridge-cases.json")).unwrap();
    let host = &corpus["host"];
    let cases = host["cases"].as_array().unwrap();
    let coverage: BTreeSet<_> = cases.iter().map(|case| case["op"].as_str().unwrap()).collect();
    assert_eq!(coverage.len(), cases.len());
    assert_eq!(coverage, get_contract().operations.iter().filter(|(_, spec)| spec.transport.as_deref() == Some("host")).map(|(op, _)| op.as_str()).collect());

    let root = std::env::temp_dir().join(format!("sqwidix-native-corpus-{}", uuid::Uuid::new_v4()));
    let work = root.join("project β");
    fs::create_dir_all(&work).unwrap();
    fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
    let cli = root.join("parity-core");
    fs::copy(fixtures_dir().join("bridge-parity-core.py"), &cli).unwrap();
    fs::set_permissions(&cli, fs::Permissions::from_mode(0o700)).unwrap();
    let sessions = root.join("sessions");
    let key = root.join(host["keyFileName"].as_str().unwrap());
    fs::write(&key, format!("{}={}\n", ["HARNESS", "API", "KEY"].join("_"), host["credential"].as_str().unwrap())).unwrap();
    fs::set_permissions(&key, fs::Permissions::from_mode(0o600)).unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let base = format!("http://{}/v1", listener.local_addr().unwrap());
    let catalog = json!({"data":[{"id":host["modelName"]}]}).to_string();
    let (http_tx, http_rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        if let Ok((mut socket, _)) = listener.accept() {
            socket.set_read_timeout(Some(Duration::from_secs(4))).unwrap();
            let mut data = Vec::new();
            while !data.ends_with(b"\r\n\r\n") && data.len() < 8192 {
                let mut byte = [0];
                if socket.read_exact(&mut byte).is_err() { break; }
                data.push(byte[0]);
            }
            let _ = http_tx.send(String::from_utf8_lossy(&data).into_owned());
            let _ = write!(socket, "HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{catalog}", catalog.len());
        }
    });
    let events = Arc::new(Mutex::new(Vec::new()));
    let bridge = LocalFolderBridge::with_native_handlers(BridgeOptions {
        cli: cli.to_string_lossy().into_owned(), session_dir: sessions.clone(),
        owner_api_base: host["ownerApiBase"].as_str().unwrap().into(), store_file: root.join("shell.json"),
        key_file: None, known_hosts: None, version: "0.0.4".into(),
        picker: Arc::new({ let path = work.to_string_lossy().into_owned(); move || { let path = path.clone(); Box::pin(async move { Some(path) }) } }),
        emit: Some(Arc::new({ let events = events.clone(); move |event| events.lock().unwrap().push(serde_json::to_value(event).unwrap()) })),
    }, Some(Arc::new(|_, _| Box::pin(async { true }))), None,
       Some(Arc::new({ let path = key.to_string_lossy().into_owned(); move || { let path = path.clone(); Box::pin(async move { Some(path) }) } })));
    let chosen = bridge.rpc(json!({"type":"folder.choose"})).await;
    assert_eq!(chosen["ok"], true, "{chosen}");
    let id = chosen["data"]["id"].clone();
    let mut vars = BTreeMap::from([
        ("WORKSPACE".into(), json!(work)), ("SESSIONS".into(), json!(sessions)), ("FOLDER_ID".into(), id.clone()),
        ("BASE_URL".into(), json!(base)), ("MODEL_NAME".into(), host["modelName"].clone()),
        ("PASTED_CREDENTIAL".into(), host["pastedCredential"].clone()), ("KEY_FILE_NAME".into(), host["keyFileName"].clone()),
        ("CORE_PREVIEW".into(), host["corePreview"].clone()),
    ]);
    for case in cases {
        let op = case["op"].as_str().unwrap();
        let params = if case["params"].is_null() { json!({}) } else { expanded(&case["params"], &vars) };
        let mut request = json!({"type":"invoke", "op":op, "params":params});
        if case["folder"] == true { request["folderId"] = id.clone(); }
        if case["confirm"] == true {
            let mut consent = request.clone(); consent["type"] = json!("confirm.request");
            let result = bridge.rpc(consent).await;
            assert_eq!(result["data"]["confirmed"], true, "{op}: {result}");
            request["confirmationId"] = result["data"]["confirmationId"].clone();
        }
        let before = receipts(&root, "cli.jsonl").len();
        let cli_case = &case["cli"];
        if cli_case.is_object() {
            let frames = if cli_case["frames"].is_array() { &cli_case["frames"] } else { &case["frames"] };
            let mut response = json!({"frames":expanded(frames, &vars),"exit":cli_case["exit"]});
            if case["exportBytes"].is_string() { response["exportBytes"] = case["exportBytes"].clone(); }
            fs::write(root.join("response.json"), response.to_string()).unwrap();
        }
        let response = bridge.rpc(request).await;
        assert_eq!(response["ok"], true, "{op}: {response}");
        let data = &response["data"];
        assert_eq!(data["ok"], true, "{op}: {data}");
        assert_eq!(data["exitCode"], 0, "{op}");
        let frame = &data["frames"][0];
        let rows = receipts(&root, "cli.jsonl");
        assert_eq!(rows.len(), before + usize::from(cli_case.is_object()), "{op}");
        match case["effect"].as_str() {
            Some("staged-key") => {
                assert!(uuid::Uuid::parse_str(frame["modelKeyId"].as_str().unwrap()).is_ok());
                assert!(!sessions.join("model-credentials").exists());
                vars.insert("STAGED_KEY_ID".into(), frame["modelKeyId"].clone());
            }
            Some("key-picker") => {
                assert!(uuid::Uuid::parse_str(frame["modelKeyId"].as_str().unwrap()).is_ok());
                vars.insert("MODEL_KEY_ID".into(), frame["modelKeyId"].clone());
            }
            Some("model-probe") => {
                let request = http_rx.recv_timeout(Duration::from_secs(2)).unwrap();
                assert!(request.starts_with("GET /v1/models HTTP/"));
                assert!(request.to_lowercase().contains(&format!("authorization: bearer {}", host["credential"].as_str().unwrap())));
            }
            Some("private-config") => {
                vars.insert("SESSIONS_QUOTED".into(), json!(json!(sessions).to_string()));
                vars.insert("BASE_URL_QUOTED".into(), json!(json!(base).to_string()));
                vars.insert("KEY_FILE_QUOTED".into(), json!(json!(key).to_string()));
                let expected = expanded(&host["desktopConfig"], &vars);
                assert_eq!(fs::read_to_string(sessions.join("desktop.toml")).unwrap(), expected.as_str().unwrap());
            }
            Some("persisted-model") => {
                let stored: Value = serde_json::from_str(&fs::read_to_string(root.join("shell.json")).unwrap()).unwrap();
                assert_eq!(stored["modelProfile"]["model"], host["modelName"]);
            }
            Some("start-cycle") => {
                for (name, key) in [("GRANT_ID", "grantId"), ("GRANT_EXPIRY", "expiresAt"), ("FOLDER_TOKEN", "folderToken")] {
                    vars.insert(name.into(), frame[key].clone());
                    assert!(!frame[key].is_null());
                }
                vars.insert("CONFIG".into(), json!(sessions.join("folders").join(format!("{}.toml", id.as_str().unwrap()))));
                let start = expanded(&host["start"]["request"], &vars);
                assert_eq!(bridge.rpc(start).await["ok"], true);
                for _ in 0..100 {
                    if events.lock().unwrap().iter().any(|event| event["kind"] == "state" && event["state"] == "running") { break; }
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
                assert!(events.lock().unwrap().iter().any(|event| event["frame"] == expanded(&host["start"]["frame"], &vars)));
                let sidecar = receipts(&root, "sidecar.jsonl");
                assert_eq!(sidecar[0]["argv"], expanded(&host["start"]["argv"], &vars));
                let mut command = sidecar[1].clone(); command.as_object_mut().unwrap().remove("id");
                assert_eq!(command, expanded(&host["start"]["stdin"], &vars));
            }
            Some("stop-cycle") => {
                for _ in 0..100 {
                    if events.lock().unwrap().iter().any(|event| event["kind"] == "state" && event["state"] == "ended") { break; }
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
                let mut stopped = receipts(&root, "sidecar.jsonl").into_iter().find(|row| row["cmd"] == "stop").unwrap();
                stopped.as_object_mut().unwrap().remove("id");
                assert_eq!(stopped, host["stop"]["stdin"]);
            }
            Some("opaque-preview") => {
                assert!(uuid::Uuid::parse_str(frame["previewToken"].as_str().unwrap()).is_ok());
                assert!(!data.to_string().contains(host["corePreview"].as_str().unwrap()));
                vars.insert("PREVIEW_ID".into(), frame["previewToken"].clone());
            }
            Some("private-export") => {
                let argv = rows[before]["argv"].as_array().unwrap();
                let idx = argv.iter().position(|v| v == "--output").unwrap();
                let path = PathBuf::from(argv[idx + 1].as_str().unwrap());
                assert_eq!(fs::read_to_string(&path).unwrap(), case["exportBytes"].as_str().unwrap());
                assert_eq!(fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
                vars.insert("EXPORT_FILE".into(), json!(path));
            }
            Some("private-diagnostics") => {
                vars.insert("DIAGNOSTIC_ID".into(), frame["id"].clone());
                vars.insert("DIAGNOSTIC_SIZE".into(), frame["sizeBytes"].clone());
                let mut artifacts = fs::read_dir(sessions.join("diagnostics")).unwrap();
                let path = artifacts.next().unwrap().unwrap().path();
                assert!(artifacts.next().is_none());
                assert_eq!(fs::metadata(&path).unwrap().len(), frame["sizeBytes"].as_u64().unwrap());
            }
            _ => {}
        }
        assert_eq!(data["frames"], expanded(&case["frames"], &vars), "{op}");
        if cli_case.is_object() {
            assert_eq!(rows[before]["argv"], expanded(&cli_case["argv"], &vars), "{op}");
            assert_eq!(rows[before]["stdin"], expanded(&cli_case["stdin"], &vars), "{op}");
        }
    }
    bridge.shutdown(2000).await;
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn secret_paths_parity_and_vcs_deny() {
    assert!(!safe_rel_path(".env"));
    assert!(!safe_rel_path(".env.production"));
    assert!(!safe_rel_path("keys/id_ed25519"));
    assert!(!safe_rel_path("secrets.yaml"));
    assert!(!safe_rel_path(".git/config"));
    assert!(!safe_rel_path(".harness/cycles/c-1/manifest.json"));
    assert!(!safe_rel_path("harness.toml"));
    assert!(safe_rel_path(".gitignore"));
    assert!(safe_rel_path("src/app.ts"));
}

#[test]
fn no_global_tauri_and_only_harness_rpc() {
    let conf: Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
    assert_eq!(conf["app"]["withGlobalTauri"], false);
    assert_eq!(RPC_CHANNEL, "harness:rpc");
    assert_eq!(EVENT_CHANNEL, "harness:event");
    assert!(harness_desktop_lib::INIT_BRIDGE_SCRIPT.contains("harnessDesktop"));
    assert!(!harness_desktop_lib::INIT_BRIDGE_SCRIPT.contains("window.__TAURI__ ="));
}

#[tokio::test]
async fn stream_stop_and_close_shutdown() {
    let tmp = std::env::temp_dir().join(format!("tauri-stop-{}", uuid::Uuid::new_v4()));
    let bridge = LocalFolderBridge::new(BridgeOptions {
        cli: "/bin/sleep".into(),
        session_dir: tmp.join("sessions"),
        owner_api_base: "https://owner.invalid".into(),
        store_file: tmp.join("shell.json"),
        key_file: None,
        known_hosts: None,
        version: "0.1.0".into(),
        picker: Arc::new(|| Box::pin(async { None })),
        emit: None,
    });

    let not_found = bridge
        .rpc(json!({ "type": "stream.stop", "streamId": "00000000-0000-4000-8000-000000000099" }))
        .await;
    assert_eq!(not_found["ok"], true);
    assert_eq!(not_found["data"]["status"], "not_found");

    let info = bridge.rpc(json!({ "type": "app.info" })).await;
    assert_eq!(info["ok"], true);
    assert!(info["data"].get("cli").is_none());

    bridge.shutdown(500).await;
    let _ = fs::remove_dir_all(&tmp);
}
