use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use tauri::{AppHandle, Emitter, EventTarget, Manager, RunEvent, State, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent};
use tokio::sync::oneshot;

use bridge::{BridgeOptions, ConfirmFn, FolderPickerFn, LocalFolderBridge, UnlockFn};
use ipc::{BridgeError, EVENT_CHANNEL};

pub mod bridge;
pub mod contract;
pub mod cycle;
mod desktop_data;
pub mod guard;
pub mod ipc;
pub mod runner;
pub mod secret_paths_generated;
pub mod store;

struct BridgeState {
    bridge: Arc<LocalFolderBridge>,
    shutting_down: Arc<AtomicBool>,
    renderer: Url,
}

/// Narrow `init-bridge` injected without `window.__TAURI__`: exposes ONLY `window.harnessDesktop = { rpc, onEvent }`.
pub const INIT_BRIDGE_SCRIPT: &str = r#"
(function () {
  if (typeof window === "undefined" || window.top !== window || window.harnessDesktop) return;
  var internals = window.__TAURI_INTERNALS__;
  if (!internals || typeof internals.invoke !== "function") return;
  var invoke = internals.invoke.bind(internals);
  Object.defineProperty(window, "harnessDesktop", {
    configurable: false,
    enumerable: true,
    value: Object.freeze({
      rpc: function (request) {
        return invoke("harness_rpc", { request: request });
      },
      onEvent: function (listener) {
        if (typeof listener !== "function" || typeof internals.transformCallback !== "function") return function () {};
        var active = true;
        var handler = internals.transformCallback(function (ev) {
          if (active) listener(ev && ev.payload !== undefined ? ev.payload : ev);
        });
        var registration = invoke("plugin:event|listen", {
          event: "harness:event",
          target: { kind: "WebviewWindow", label: "main" },
          handler: handler
        }).catch(function () {
          active = false;
          internals.unregisterCallback(handler);
          return null;
        });
        return function () {
          if (!active) return;
          active = false;
          registration.then(function (id) {
            if (id === null) return;
            return invoke("plugin:event|unlisten", { event: "harness:event", eventId: id });
          }).catch(function () {}).finally(function () {
            internals.unregisterCallback(handler);
          });
        };
      }
    })
  });
})();
"#;

fn renderer_url() -> Url {
    #[cfg(debug_assertions)]
    if let Some(raw) = desktop_data::desktop_env("SQWIDIX_RENDERER_URL", "HARNESS_RENDERER_URL") {
        if let Ok(url) = Url::parse(&raw) {
            if matches!(url.scheme(), "http" | "https") && url.host_str().is_some() && url.username().is_empty() && url.password().is_none() {
                return url;
            }
        }
    }
    let raw = if cfg!(windows) || cfg!(target_os = "android") { "http://tauri.localhost/" } else { "tauri://localhost" };
    Url::parse(raw).expect("valid packaged renderer URL")
}

pub fn matches_renderer_url(raw: &str, expected: &Url) -> bool {
    let Ok(mut actual) = Url::parse(raw) else { return false };
    let mut expected = expected.clone();
    // Query/hash are renderer state; origin and exact main document path are fixed.
    actual.set_query(None);
    actual.set_fragment(None);
    expected.set_query(None);
    expected.set_fragment(None);
    if expected.scheme() == "tauri" && expected.path().is_empty() && actual.path() == "/" {
        expected.set_path("/");
    }
    actual == expected
}

pub fn is_allowed_tauri_url(raw: &str) -> bool {
    matches_renderer_url(raw, &renderer_url())
}

fn is_allowed_sender(window: &WebviewWindow, expected: &Url) -> bool {
    if window.label() != "main" {
        return false;
    }
    window.url().is_ok_and(|url| matches_renderer_url(url.as_str(), expected))
}

#[tauri::command]
async fn harness_rpc(
    window: WebviewWindow,
    state: State<'_, BridgeState>,
    request: serde_json::Value,
) -> Result<serde_json::Value, BridgeError> {
    if !is_allowed_sender(&window, &state.renderer) {
        return Ok(serde_json::json!({
            "ok": false,
            "error": BridgeError::forbidden("forbidden", "unauthorized sender window or origin")
        }));
    }
    Ok(state.bridge.rpc(request).await)
}

fn owner_api_base(data_dir: &std::path::Path) -> String {
    if let Some(from_env) = desktop_data::desktop_env("SQWIDIX_OWNER_API_BASE", "HARNESS_OWNER_API_BASE") {
        return from_env;
    }
    let cfg = data_dir.join("owner.json");
    if let Ok(raw) = std::fs::read_to_string(cfg) {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&raw) {
            if let Some(base) = val.get("ownerApiBase").and_then(|v| v.as_str()) {
                if base.starts_with("https://") {
                    return base.to_string();
                }
            }
        }
    }
    "https://drakuru.com".to_string()
}

fn executable_file(path: &std::path::Path) -> Option<String> {
    use std::os::unix::fs::PermissionsExt;
    if !path.is_absolute() { return None; }
    let metadata = std::fs::symlink_metadata(path).ok()?;
    if !metadata.is_file() || metadata.permissions().mode() & 0o111 == 0 { return None; }
    path.to_str().map(str::to_owned)
}

fn find_cli(app: &AppHandle) -> Option<String> {
    let bundled = app.path().resource_dir().ok().map(|root| root.join("sqwidix-engine").join("sqwidix"));
    let bundled_executable = bundled.as_deref().and_then(executable_file);
    if bundled_executable.is_some() { return bundled_executable; }
    #[cfg(debug_assertions)]
    {
        // Never hide corrupt installation resources by falling back to a different engine.
        if bundled.as_deref().is_some_and(|path| !matches!(std::fs::symlink_metadata(path), Err(err) if err.kind() == std::io::ErrorKind::NotFound)) {
            return None;
        }
        if let Some(configured) = desktop_data::desktop_env("SQWIDIX_CLI", "HARNESS_CLI") {
            return executable_file(std::path::Path::new(&configured));
        }
        let checkout = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../harness/.venv/bin");
        return executable_file(&checkout.join("sqwidix")).or_else(|| executable_file(&checkout.join("harness")));
    }
    #[cfg(not(debug_assertions))]
    None
}

fn show_engine_missing(app: &AppHandle) {
    use tauri_plugin_dialog::{DialogExt, MessageDialogKind};
    let app = app.clone();
    #[cfg(debug_assertions)]
    let message = "The Sqwidix engine could not be loaded. Reinstall Sqwidix or configure an absolute SQWIDIX_CLI executable for development.";
    #[cfg(not(debug_assertions))]
    let message = "The bundled Sqwidix engine is missing or damaged. Reinstall Sqwidix from its original package.";
    let exit = app.clone();
    app.dialog().message(message).title("Sqwidix engine unavailable").kind(MessageDialogKind::Error)
        .show(move |_| exit.exit(1));
}

fn picker(app: AppHandle, folder: bool) -> FolderPickerFn {
    Arc::new(move || {
        let handle = app.clone();
        Box::pin(async move {
            use tauri_plugin_dialog::DialogExt;
            let parent = handle.get_webview_window("main")?;
            let (tx, rx) = oneshot::channel();
            let dlg = handle.dialog().file().set_parent(&parent);
            let on_pick = move |entry: Option<tauri_plugin_dialog::FilePath>| {
                let _ = tx.send(entry.and_then(|p| p.into_path().ok()).and_then(|p| p.into_os_string().into_string().ok()));
            };
            if folder {
                dlg.set_title("Выберите рабочую папку проекта").pick_folder(on_pick);
            } else {
                dlg.set_title("Choose a model API key file (0600)").pick_file(on_pick);
            }
            rx.await.ok().flatten()
        })
    })
}

#[cfg(target_os = "linux")]
fn native_confirm(app: AppHandle) -> ConfirmFn {
    Arc::new(move |_op, summary| {
        let handle = app.clone();
        Box::pin(async move {
            use gtk::prelude::*;
            let Some(parent) = handle.get_webview_window("main") else { return false };
            let (tx, rx) = oneshot::channel();
            let window = parent.clone();
            if parent.run_on_main_thread(move || {
                let Ok(parent) = window.gtk_window() else { return };
                let dlg = gtk::MessageDialog::builder().title("Confirm action").transient_for(&parent)
                    .modal(true).destroy_with_parent(true).message_type(gtk::MessageType::Question)
                    .text(summary).use_markup(false).build();
                dlg.add_button("Cancel", gtk::ResponseType::Cancel);
                dlg.add_button("Allow once", gtk::ResponseType::Accept);
                dlg.set_default_response(gtk::ResponseType::Cancel);
                let tx = std::rc::Rc::new(std::cell::RefCell::new(Some(tx)));
                let on_destroy = tx.clone();
                dlg.connect_destroy(move |_| { if let Some(tx) = on_destroy.borrow_mut().take() { let _ = tx.send(false); } });
                dlg.connect_response(move |dialog, response| {
                    if let Some(tx) = tx.borrow_mut().take() { let _ = tx.send(response == gtk::ResponseType::Accept); }
                    // SAFETY: Executed on GTK's main thread; no dialog fields are accessed after destruction.
                    unsafe { dialog.destroy() };
                });
                dlg.show_all();
            }).is_err() { return false }
            rx.await.unwrap_or(false)
        })
    })
}

#[cfg(not(target_os = "linux"))]
fn native_confirm(app: AppHandle) -> ConfirmFn {
    Arc::new(move |_op, summary| {
        let handle = app.clone();
        Box::pin(async move {
            use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
            let (tx, rx) = oneshot::channel();
            handle.dialog().message(summary).title("Confirm action").kind(MessageDialogKind::Warning)
                .buttons(MessageDialogButtons::OkCancelCustom("Allow once".into(), "Cancel".into()))
                .show(move |accepted| { let _ = tx.send(accepted); });
            rx.await.unwrap_or(false)
        })
    })
}

#[cfg(target_os = "linux")]
fn native_unlock(app: AppHandle) -> UnlockFn {
    let active = Arc::new(AtomicBool::new(false));
    Arc::new(move || {
        let handle = app.clone();
        let active = active.clone();
        Box::pin(async move {
            use gtk::prelude::*;
            let parent = handle.get_webview_window("main")?;
            if active.swap(true, Ordering::SeqCst) {
                return None;
            }
            let (tx, rx) = oneshot::channel();
            let window = parent.clone();
            let closed = active.clone();
            if parent.run_on_main_thread(move || {
                let Ok(parent) = window.gtk_window() else { closed.store(false, Ordering::SeqCst); return };
                let dlg = gtk::Dialog::builder().title("Unlock owner access").transient_for(&parent)
                    .modal(true).resizable(false).destroy_with_parent(true).default_width(420).build();
                dlg.add_button("Cancel", gtk::ResponseType::Cancel);
                dlg.add_button("Unlock", gtk::ResponseType::Accept);
                dlg.set_default_response(gtk::ResponseType::Accept);
                let area = dlg.content_area();
                area.set_border_width(16);
                let label = gtk::Label::new(Some("Owner password"));
                label.set_xalign(0.0);
                let entry = gtk::Entry::new();
                entry.set_visibility(false);
                entry.set_input_purpose(gtk::InputPurpose::Password);
                entry.set_max_length(1024);
                entry.set_activates_default(true);
                area.pack_start(&label, false, false, 4);
                area.pack_start(&entry, false, false, 4);
                let tx = std::rc::Rc::new(std::cell::RefCell::new(Some(tx)));
                let on_destroy = tx.clone();
                dlg.connect_destroy(move |_| {
                    closed.store(false, Ordering::SeqCst);
                    if let Some(tx) = on_destroy.borrow_mut().take() { let _ = tx.send(None); }
                });
                let input = entry.clone();
                dlg.connect_response(move |dialog, response| {
                    let entered = (response == gtk::ResponseType::Accept).then(|| input.text().to_string());
                    input.set_text("");
                    if let Some(tx) = tx.borrow_mut().take() { let _ = tx.send(entered); }
                    // SAFETY: Executed on GTK's main thread; no dialog fields are accessed after destruction.
                    unsafe { dialog.destroy() };
                });
                dlg.show_all();
                entry.grab_focus();
            }).is_err() {
                active.store(false, Ordering::SeqCst);
                return None;
            }
            rx.await.ok().flatten()
        })
    })
}

#[cfg(not(target_os = "linux"))]
fn native_unlock(_app: AppHandle) -> UnlockFn {
    Arc::new(|| Box::pin(async { None }))
}

#[cfg(target_os = "linux")]
fn require_webkit_sandbox() -> bool {
    use webkit2gtk::{WebContext, WebContextExt};
    if std::env::var_os("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS").is_some()
        || std::env::var_os("WEBKIT_ENABLE_DEBUG_PERMISSIONS_IN_SANDBOX").is_some()
        || std::env::args_os().any(|argument| argument == "--no-sandbox")
    {
        return false;
    }
    WebContext::default().is_some_and(|context| {
        context.set_sandbox_enabled(true);
        context.is_sandbox_enabled()
    })
}

pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .setup(|app| {
            let handle = app.handle().clone();
            #[cfg(target_os = "linux")]
            if !require_webkit_sandbox() {
                eprintln!("Sqwidix refuses to start without the WebKit renderer sandbox.");
                handle.exit(1);
                return Ok(());
            }
            let Some(cli) = find_cli(&handle) else {
                show_engine_missing(&handle);
                return Ok(());
            };
            let current = handle.path().app_data_dir()?;
            let data_dir = desktop_data::prepare_data_dir(&current)?;

            let home_dir = handle.path().home_dir().unwrap_or_else(|_| data_dir.clone());
            let ssh_dir = home_dir.join(".ssh");
            let key_file = ssh_dir.join("harness_ed25519");
            let known_hosts = ssh_dir.join("known_hosts");

            let renderer = renderer_url();
            let emit_handle = handle.clone();
            let bridge = LocalFolderBridge::with_native_handlers(BridgeOptions {
                cli,
                session_dir: data_dir.join("sessions"),
                owner_api_base: owner_api_base(&data_dir),
                store_file: data_dir.join("shell.json"),
                key_file: key_file.exists().then(|| key_file.to_string_lossy().into_owned()),
                known_hosts: known_hosts.exists().then(|| known_hosts.to_string_lossy().into_owned()),
                version: app.package_info().version.to_string(),
                picker: picker(handle.clone(), true),
                emit: Some(Arc::new(move |ev| {
                    let _ = emit_handle.emit_to(EventTarget::webview_window("main"), EVENT_CHANNEL, ev);
                })),
            }, Some(native_confirm(handle.clone())), Some(native_unlock(handle.clone())), Some(picker(handle.clone(), false)));

            let mut config = app.config().app.windows.iter().find(|window| window.label == "main")
                .expect("configured main window").clone();
            config.url = if matches!(renderer.scheme(), "http" | "https") && !matches!(renderer.host_str(), Some("tauri.localhost")) {
                WebviewUrl::External(renderer.clone())
            } else {
                WebviewUrl::App("index.html".into())
            };
            let renderer_state = renderer.clone();
            #[cfg(target_os = "linux")]
            let visible = std::mem::replace(&mut config.visible, false);
            let window = WebviewWindowBuilder::from_config(app, &config)?
                .initialization_script(INIT_BRIDGE_SCRIPT)
                .on_navigation(move |url| matches_renderer_url(url.as_str(), &renderer))
                .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
                .build()?;
            #[cfg(target_os = "linux")]
            {
                use webkit2gtk::{WebContextExt, WebViewExt};
                // Wry owns a separate WebContext. Check this WebView before
                // exposing its window or registering the privileged bridge state.
                let enabled = Arc::new(AtomicBool::new(false));
                let checked = enabled.clone();
                window.with_webview(move |webview| {
                    checked.store(webview.inner().context().is_some_and(|context| context.is_sandbox_enabled()), Ordering::Relaxed);
                })?;
                if !enabled.load(Ordering::Relaxed) {
                    eprintln!("Sqwidix refuses to start without the WebKit renderer sandbox.");
                    handle.exit(1);
                    return Ok(());
                }
            }
            app.manage(BridgeState {
                bridge,
                shutting_down: Arc::new(AtomicBool::new(false)),
                renderer: renderer_state,
            });
            #[cfg(target_os = "linux")]
            if visible { window.show()?; }
            #[cfg(not(target_os = "linux"))]
            let _ = window;
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let Some(state) = window.try_state::<BridgeState>() else { return };
                api.prevent_close();
                if !state.shutting_down.swap(true, Ordering::SeqCst) {
                    let bridge = Arc::clone(&state.bridge);
                    let app = window.app_handle().clone();
                    tauri::async_runtime::spawn(async move {
                        bridge.shutdown(5000).await;
                        app.exit(0);
                    });
                }
            }
        })
        .invoke_handler(tauri::generate_handler![harness_rpc])
        .build(tauri::generate_context!())
        .expect("error while building tauri application");

    app.run(|app, event| {
        if let RunEvent::ExitRequested { api, code, .. } = event {
            let Some(state) = app.try_state::<BridgeState>() else { return };
            if code.is_some() && state.shutting_down.load(Ordering::SeqCst) { return; }
            api.prevent_exit();
            if !state.shutting_down.swap(true, Ordering::SeqCst) {
                let bridge = Arc::clone(&state.bridge);
                let handle = app.clone();
                tauri::async_runtime::spawn(async move {
                    bridge.shutdown(5000).await;
                    handle.exit(0);
                });
            }
        }
    });
}
