pub mod bridge;
pub mod contract;
pub mod guard;
pub mod ipc;
pub mod runner;
pub mod store;

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::Value;
use tauri::{AppHandle, Emitter, Manager, State};
use tauri_plugin_dialog::DialogExt;

use crate::bridge::{BridgeOptions, LocalFolderBridge};
use crate::ipc::EVENT_CHANNEL;

#[tauri::command]
async fn harness_rpc(
    state: State<'_, Arc<LocalFolderBridge>>,
    request: Value,
) -> Result<Value, String> {
    Ok(state.inner().rpc(request).await)
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .setup(|app| {
            let app_handle = app.handle().clone();
            let base_dir: PathBuf = app_handle
                .path()
                .app_data_dir()
                .unwrap_or_else(|_| std::env::temp_dir().join("harness-desktop"));
            let config_dir = base_dir.join("harness-desktop");
            let session_dir = config_dir.join("sessions");
            let store_file = config_dir.join("shell.json");
            let cli = std::env::var("HARNESS_CLI")
                .unwrap_or_else(|_| "/usr/local/bin/harness".to_string());
            let owner_api_base = std::env::var("HARNESS_OWNER_API_BASE")
                .unwrap_or_else(|_| "https://drakuru.com".to_string());
            let key_file = std::env::var("HARNESS_KEY_FILE").ok();
            let known_hosts = std::env::var("HARNESS_KNOWN_HOSTS").ok();
            let version = app_handle.package_info().version.to_string();

            let picker_app: AppHandle = app_handle.clone();
            let picker = Arc::new(move || {
                let handle = picker_app.clone();
                Box::pin(async move {
                    let (tx, rx) = tokio::sync::oneshot::channel();
                    handle.dialog().file().pick_folder(move |folder_path| {
                        let resolved = folder_path.and_then(|fp| fp.into_path().ok()).map(|p| {
                            p.to_string_lossy().into_owned()
                        });
                        let _ = tx.send(resolved);
                    });
                    rx.await.ok().flatten()
                })
                    as std::pin::Pin<Box<dyn std::future::Future<Output = Option<String>> + Send>>
            });

            let emit_app = app_handle.clone();
            let emit = Arc::new(move |event: crate::ipc::BridgeEvent| {
                let _ = emit_app.emit(EVENT_CHANNEL, event);
            });

            let bridge = LocalFolderBridge::new(BridgeOptions {
                cli,
                session_dir,
                owner_api_base,
                store_file,
                key_file,
                known_hosts,
                version,
                picker,
                emit: Some(emit),
            });

            app.manage(bridge);
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![harness_rpc])
        .run(tauri::generate_context!())
        .expect("error while running Harness Desktop");
}
