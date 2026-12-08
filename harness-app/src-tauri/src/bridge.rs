use std::collections::{HashMap, HashSet};
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};
use tokio::sync::watch;
use uuid::Uuid;

use crate::contract::{build_command, get_contract, safe_rel_path, validate_operation_params, BuildContext, BuiltCommand};
use crate::cycle::{CycleFolder, CycleSupervisor, SidecarLaunch};
use crate::guard::assert_bound_folder;
use crate::ipc::{
    parse_request, AppInfo, AuthState, BridgeError, BridgeEvent, ErrorCategory, FlowName,
    FlowStepState, FolderDto, InvokeResult, RpcRequest, StreamState,
};
use crate::runner::{build_child_env, declared_timeout, invoke_cli, redact_value, redact_with_env};
use crate::store::{
    clear_task_cursor, config_bytes, create_private_dir, model_target, verify_model_key,
    write_private_file, ModelProfile, ShellStore,
};

const MODEL_KEY_PICK_TTL: Duration = Duration::from_secs(300);
const ROLLBACK_PREVIEW_TTL: Duration = Duration::from_secs(300);
const MODEL_TEST_TIMEOUT: Duration = Duration::from_secs(10);
const MAX_MODEL_CATALOG_BYTES: usize = 4 * 1024 * 1024;
const MAX_PASSWORD_BYTES: usize = 1024; // Shared contract-rules.json; never accept from the renderer.

#[cfg(test)]
#[path = "bridge_native_tests.rs"]
mod native_tests;

pub type FolderPickerFn = Arc<dyn Fn() -> Pin<Box<dyn std::future::Future<Output = Option<String>> + Send>> + Send + Sync>;
pub type ConfirmFn = Arc<dyn Fn(String, String) -> Pin<Box<dyn std::future::Future<Output = bool> + Send>> + Send + Sync>;
pub type UnlockFn = Arc<dyn Fn() -> Pin<Box<dyn std::future::Future<Output = Option<String>> + Send>> + Send + Sync>;
pub type EmitFn = Arc<dyn Fn(BridgeEvent) + Send + Sync>;

pub struct BridgeOptions {
    pub cli: String,
    pub session_dir: PathBuf,
    pub owner_api_base: String,
    pub store_file: PathBuf,
    pub key_file: Option<String>,
    pub known_hosts: Option<String>,
    pub version: String,
    pub picker: FolderPickerFn,
    pub emit: Option<EmitFn>,
}

struct ConfirmationRecord {
    op: String,
    folder_id: Option<String>,
    params_json: String,
    expires_at: Instant,
    used: bool,
}

#[derive(Clone)]
enum ModelKeySource {
    File { path: PathBuf, device: u64, inode: u64 },
    Staged(String),
}

#[derive(Clone)]
struct ModelPick {
    id: String,
    source: ModelKeySource,
    expires_at: Instant,
}

type PreviewKey = (String, String, String, Option<u64>); // folder id, folder token, cycle, target write sequence
struct RollbackPreview {
    expires_at: Instant,
    hashes: Map<String, Value>,
    public_id: String,
    proof: String,
    paths: Vec<String>,
}

struct BridgeState {
    store: ShellStore,
    password: Option<String>,
    unlock_revision: u64,
    model_revision: u64,
    model_pick: Option<ModelPick>,
    fallback_model_pick: Option<ModelPick>,
    streams: HashMap<String, watch::Sender<bool>>,
    grants: HashMap<String, Instant>,
    confirmations: HashMap<String, ConfirmationRecord>,
    rollback_previews: HashMap<PreviewKey, RollbackPreview>,
    applying: HashSet<String>,
    closing: bool,
}

// Last reference leaves the invocation table even when RPC is cancelled by its caller.
struct PendingCli<'a> {
    runs: &'a Mutex<HashSet<String>>,
    id: String,
}

impl Drop for PendingCli<'_> {
    fn drop(&mut self) {
        self.runs.lock().unwrap().remove(&self.id);
    }
}

pub struct LocalFolderBridge {
    cli: String,
    session_dir: PathBuf,
    owner_api_base: String,
    key_file: Option<String>,
    known_hosts: Option<String>,
    version: String,
    picker: FolderPickerFn,
    model_key_picker: Option<FolderPickerFn>,
    confirm: Option<ConfirmFn>,
    unlock: Option<UnlockFn>,
    emit: Option<EmitFn>,
    supervisor: CycleSupervisor,
    lifetime: watch::Sender<bool>,
    cli_runs: Mutex<HashSet<String>>,
    state: Mutex<BridgeState>,
}

impl LocalFolderBridge {
    pub fn new(opts: BridgeOptions) -> Arc<Self> {
        Self::with_handlers(opts, None, None)
    }

    pub fn with_handlers(opts: BridgeOptions, confirm: Option<ConfirmFn>, unlock: Option<UnlockFn>) -> Arc<Self> {
        Self::with_native_handlers(opts, confirm, unlock, None)
    }

    pub fn with_native_handlers(
        opts: BridgeOptions,
        confirm: Option<ConfirmFn>,
        unlock: Option<UnlockFn>,
        model_key_picker: Option<FolderPickerFn>,
    ) -> Arc<Self> {
        let _ = create_private_dir(&opts.session_dir);
        let store = ShellStore::new(opts.store_file);
        let supervisor = CycleSupervisor::new(opts.session_dir.clone(), opts.emit.clone());
        let (lifetime, _) = watch::channel(false);
        Arc::new(Self {
            cli: opts.cli,
            session_dir: opts.session_dir,
            owner_api_base: opts.owner_api_base,
            key_file: opts.key_file,
            known_hosts: opts.known_hosts,
            version: opts.version,
            picker: opts.picker,
            model_key_picker,
            confirm,
            unlock,
            emit: opts.emit,
            supervisor,
            lifetime,
            cli_runs: Mutex::new(HashSet::new()),
            state: Mutex::new(BridgeState {
                store,
                password: None,
                unlock_revision: 0,
                model_revision: 0,
                model_pick: None,
                fallback_model_pick: None,
                streams: HashMap::new(),
                grants: HashMap::new(),
                confirmations: HashMap::new(),
                rollback_previews: HashMap::new(),
                applying: HashSet::new(),
                closing: false,
            }),
        })
    }

    fn emit_event(&self, event: BridgeEvent) {
        if let Some(cb) = &self.emit {
            cb(event);
        }
    }

    pub fn app_info(&self) -> AppInfo {
        let contract = get_contract();
        AppInfo {
            version: self.version.clone(),
            platform: std::env::consts::OS.to_string(),
            profile: if self.key_file.is_some() && self.known_hosts.is_some() {
                "configured".to_string()
            } else {
                "missing".to_string()
            },
            operations: contract.operations.keys().cloned().collect(),
        }
    }

    pub fn auth_state(&self) -> AuthState {
        let st = self.state.lock().unwrap();
        AuthState {
            password_set: st.password.is_some(),
        }
    }

    pub fn clear_password(&self) {
        let mut st = self.state.lock().unwrap();
        st.unlock_revision = st.unlock_revision.wrapping_add(1);
        st.password = None;
    }

    fn check_open(st: &BridgeState) -> Result<(), BridgeError> {
        if st.closing {
            Err(BridgeError::new(ErrorCategory::Unavailable, "bridge_closing", "Desktop bridge is closing", None))
        } else {
            Ok(())
        }
    }

    pub async fn select_directory(&self) -> Result<Option<FolderDto>, BridgeError> {
        let selected = (self.picker)().await;
        let mut st = self.state.lock().unwrap();
        Self::check_open(&st)?;
        let Some(selected) = selected else {
            return Ok(None);
        };
        let real = assert_bound_folder(&selected)?;
        let name = real
            .file_name()
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_else(|| real.to_string_lossy().into_owned());
        let record = st.store.add_folder(real.to_string_lossy().into_owned(), name);
        Ok(Some(FolderDto {
            id: record.id,
            name: record.name,
        }))
    }

    pub fn list_folders(&self) -> Vec<FolderDto> {
        let st = self.state.lock().unwrap();
        st.store
            .folders()
            .into_iter()
            .map(|f| FolderDto { id: f.id, name: f.name })
            .collect()
    }

    pub fn forget_folder(&self, folder_id: &str) -> bool {
        let mut st = self.state.lock().unwrap();
        st.rollback_previews.retain(|(id, _, _, _), _| id != folder_id);
        st.confirmations.retain(|_, confirmation| confirmation.folder_id.as_deref() != Some(folder_id));
        st.store.remove_folder(folder_id)
    }

    fn write_config(&self, folder: Option<(&str, &Path)>, profile: &ModelProfile) -> Result<String, BridgeError> {
        let file = match folder {
            Some((id, _)) => self.session_dir.join("folders").join(format!("{id}.toml")),
            None => self.session_dir.join("desktop.toml"),
        };
        let body = config_bytes(folder.map(|(_, path)| path), &self.session_dir, &self.owner_api_base, profile);
        write_private_file(&file, body.as_bytes())
            .map_err(|_| BridgeError::protocol("config_write_failed", "failed to write desktop CLI config"))?;
        Ok(file.to_string_lossy().into_owned())
    }

    fn cli_config(&self, folder: Option<(&str, &Path)>) -> Result<(String, HashMap<String, String>), BridgeError> {
        let st = self.state.lock().unwrap();
        Self::check_open(&st)?;
        let mut profile = st.store.model_profile();
        let mut redactions = HashMap::new();
        if let Some(key) = &profile.key_file {
            let key = verify_model_key(key)?;
            profile.key_file = Some(key.path);
            redactions.insert("HARNESS_API_KEY".to_string(), key.secret);
        }
        if let Some(pw) = &st.password {
            redactions.insert("HARNESS_OWNER_PASSWORD".to_string(), pw.clone());
        }
        Ok((self.write_config(folder, &profile)?, redactions))
    }

    fn grant_key(kind: &str, folder_id: &str, staging_id: Option<&str>) -> String {
        format!("{kind}:{folder_id}:{}", staging_id.unwrap_or(""))
    }

    fn has_grant_locked(st: &BridgeState, kind: &str, folder_id: &str, staging_id: Option<&str>) -> bool {
        let key = Self::grant_key(kind, folder_id, staging_id);
        st.grants
            .get(&key)
            .map(|exp| *exp > Instant::now())
            .unwrap_or(false)
    }

    fn existing_file(path: &Option<String>, require_private_mode: bool) -> Result<Option<String>, BridgeError> {
        let Some(p) = path else {
            return Ok(None);
        };
        let Ok(meta) = fs::symlink_metadata(p) else {
            return Ok(None);
        };
        if meta.file_type().is_symlink() || !meta.is_file() {
            return Ok(None);
        }
        if require_private_mode && (meta.permissions().mode() & 0o077) != 0 {
            return Err(BridgeError::forbidden(
                "insecure_key_file",
                "SSH private key must have 0600 permissions",
            ));
        }
        Ok(Some(p.clone()))
    }

    fn canonical_json(val: &Map<String, Value>) -> String {
        serde_json::to_string(val).unwrap_or_default()
    }

    fn op_uses_owner_password(op: &str) -> bool {
        op.starts_with("task.")
            || op.starts_with("sync.")
            || op.starts_with("server.")
            || op.starts_with("parity.")
            || op.starts_with("desktop.")
            || op.starts_with("execution.")
    }

    async fn model_operation(&self, op: &str, params: &Map<String, Value>) -> Result<InvokeResult, BridgeError> {
        if op == "model.get" {
            let st = self.state.lock().unwrap();
            return Ok(native_frame(op, model_summary(&st.store.model_profile(), st.store.has_saved_model_profile(), &self.session_dir)));
        }
        if op == "model.stageKey" {
            let secret = param_str(params, "modelKeyInput");
            if secret.is_empty() || secret.len() > 8192 || !secret.bytes().all(|b| (0x21..=0x7e).contains(&b)) {
                return Err(BridgeError::invalid_request("invalid_model_key", "Enter a valid API key without spaces or control characters"));
            }
            let mut st = self.state.lock().unwrap();
            Self::check_open(&st)?;
            let id = Uuid::new_v4().to_string();
            st.model_revision = st.model_revision.wrapping_add(1);
            st.model_pick = Some(ModelPick { id: id.clone(), source: ModelKeySource::Staged(secret.into()), expires_at: Instant::now() + MODEL_KEY_PICK_TTL });
            return Ok(native_frame(op, json!({ "modelKeyId": id, "keyFileName": null })));
        }
        if op == "model.pickKey" {
            let picker = self.model_key_picker.as_ref().ok_or_else(|| BridgeError::new(
                ErrorCategory::Unavailable, "model_key_picker_unavailable", "Native model key picker is unavailable", None,
            ))?;
            let revision = self.state.lock().unwrap().model_revision;
            let picked = picker().await;
            let mut st = self.state.lock().unwrap();
            Self::check_open(&st)?;
            if st.model_revision != revision {
                return Err(BridgeError::conflict("model_profile_changed", "Model settings changed; review the selection and retry"));
            }
            let Some(path) = picked else {
                return Ok(native_frame(op, json!({ "modelKeyId": null, "keyFileName": null })));
            };
            let key = verify_model_key(Path::new(&path))?;
            let id = Uuid::new_v4().to_string();
            let summary = json!({ "modelKeyId": id, "keyFileName": key.path.file_name().and_then(|s| s.to_str()) });
            st.model_revision = st.model_revision.wrapping_add(1);
            let selection = ModelPick { id, source: ModelKeySource::File { path: key.path, device: key.device, inode: key.inode }, expires_at: Instant::now() + MODEL_KEY_PICK_TTL };
            if params.get("pickFallbackKey").and_then(Value::as_bool) == Some(true) {
                st.fallback_model_pick = Some(selection);
            } else {
                st.model_pick = Some(selection);
            }
            return Ok(native_frame(op, summary));
        }

        let mut target = model_target(param_str(params, "baseUrl"), param_str(params, "model"))?;
        let pick_id = params.get("modelKeyId").and_then(Value::as_str);
        let clear = params.get("clearModelKey").and_then(Value::as_bool) == Some(true);
        if clear && pick_id.is_some() {
            return Err(BridgeError::invalid_request("invalid_model_key_file", "Choose or clear the key, not both"));
        }
        let (revision, pick, key_path) = {
            let st = self.state.lock().unwrap();
            let pick = pick_id.map(|id| {
                st.model_pick.as_ref().filter(|pick| pick.id == id && pick.expires_at > Instant::now()).cloned()
                    .ok_or_else(|| BridgeError::forbidden("model_key_selection_expired", "Choose the key file again in the native picker"))
            }).transpose()?;
            let key_path = match (clear, pick.as_ref().map(|p| &p.source)) {
                (true, _) | (_, Some(ModelKeySource::Staged(_))) => None,
                (_, Some(ModelKeySource::File { path, .. })) => Some(path.clone()),
                (_, None) => st.store.model_profile().key_file,
            };
            (st.model_revision, pick, key_path)
        };
        let purpose = if op == "model.test" { "Test the model connection" } else { "Save the model provider" };
        let staged = pick.as_ref().and_then(|selection| match &selection.source { ModelKeySource::Staged(s) => Some(s), _ => None });
        let key_label = if staged.is_some() { "with the entered API key".into() } else {
            key_path.as_ref().and_then(|p| p.file_name()).map(|s| format!("with API key file {}", s.to_string_lossy())).unwrap_or_else(|| "without an API key".into())
        };
        let summary = format!("{purpose} at {} for model {} {key_label}?", target.base_url, target.model);
        let consent = match &self.confirm {
            Some(confirm) => confirm(op.to_string(), summary).await,
            None => false,
        };
        let secret = {
            let mut st = self.state.lock().unwrap();
            Self::check_open(&st)?;
            if !consent {
                return Err(BridgeError::forbidden("confirmation_required", "Model provider confirmation was declined"));
            }
            if st.model_revision != revision || pick.as_ref().is_some_and(|p| !st.model_pick.as_ref().is_some_and(|current| current.id == p.id && current.expires_at > Instant::now())) {
                return Err(BridgeError::conflict("model_profile_changed", "Model settings changed; review the selection and retry"));
            }
            let key = key_path.as_deref().map(verify_model_key).transpose()?;
            if let Some(ModelKeySource::File { device, inode, .. }) = pick.as_ref().map(|p| &p.source) {
                if !key.as_ref().is_some_and(|key| key.device == *device && key.inode == *inode) {
                    return Err(BridgeError::forbidden("model_key_file_changed", "The key file changed; choose it again in the native picker"));
                }
            }
            if op == "model.save" {
                let fb_url = param_str(params, "fallbackBaseUrl").trim();
                let fb_model = param_str(params, "fallbackModel").trim();
                if !fb_url.is_empty() || !fb_model.is_empty() {
                    let fb = model_target(fb_url, fb_model)?;
                    target.fallback_base_url = Some(fb.base_url);
                    target.fallback_model = Some(fb.model);
                }
                let fb_key = param_str(params, "fallbackKeyFile").trim();
                let fb_pick_id = params.get("fallbackModelKeyId").and_then(Value::as_str);
                let clear_fallback = params.get("clearFallbackModelKey").and_then(Value::as_bool) == Some(true);
                let has_target = target.fallback_base_url.is_some();
                let credential_options = usize::from(fb_pick_id.is_some()) + usize::from(!fb_key.is_empty()) + usize::from(clear_fallback);
                if (!has_target && (fb_pick_id.is_some() || !fb_key.is_empty())) || credential_options > 1 {
                    return Err(BridgeError::invalid_request("invalid_model_key_file", "Choose a fallback target and a single credential option"));
                }
                let saved = st.store.model_profile();
                if let Some(id) = fb_pick_id {
                    let selected = st.fallback_model_pick.as_ref().filter(|p| p.id == id && p.expires_at > Instant::now());
                    let Some(ModelKeySource::File { path, device, inode }) = selected.map(|p| &p.source) else {
                        return Err(BridgeError::forbidden("model_key_selection_expired", "Choose the fallback key file again in the native picker"));
                    };
                    let verified = verify_model_key(path)?;
                    if verified.device != *device || verified.inode != *inode {
                        return Err(BridgeError::forbidden("model_key_file_changed", "The key file changed; choose it again in the native picker"));
                    }
                    target.fallback_key_file = Some(verified.path);
                } else if !fb_key.is_empty() {
                    target.fallback_key_file = Some(verify_model_key(Path::new(fb_key))?.path);
                } else if !clear_fallback && has_target && target.fallback_base_url == saved.fallback_base_url && target.fallback_model == saved.fallback_model {
                    target.fallback_key_file = saved.fallback_key_file;
                }
                if let Some(wait_val) = params.get("waitWindowS") {
                    let Some(wait) = wait_val.as_f64().filter(|w| w.is_finite() && (0.0..=600.0).contains(w)) else {
                        return Err(BridgeError::invalid_request("invalid_wait_window", "Wait window must be between 0 and 600 seconds"));
                    };
                    if wait > 0.0 {
                        target.wait_window_s = Some(wait);
                    }
                }
                let managed = staged.map(|value| crate::store::write_managed_model_key(&self.session_dir, value)).transpose()
                    .map_err(|_| BridgeError::protocol("model_key_write_failed", "failed to save the API key privately"))?;
                target.key_file = managed.clone().or_else(|| key.map(|key| key.path));
                // Never bind a staged credential to a durable profile until native consent succeeded.
                if let Err(error) = self.write_config(None, &target) {
                    if let Some(path) = managed { let _ = fs::remove_file(path); }
                    return Err(error);
                }
                if st.store.save_model_profile(target.clone()).is_err() {
                    let _ = self.write_config(None, &st.store.model_profile());
                    if let Some(path) = managed { let _ = fs::remove_file(path); }
                    return Err(BridgeError::protocol("model_profile_write_failed", "failed to save model profile"));
                }
                st.model_revision = st.model_revision.wrapping_add(1);
                st.model_pick = None;
                st.fallback_model_pick = None;
                return Ok(native_frame(op, model_summary(&target, true, &self.session_dir)));
            }
            staged.cloned().or_else(|| key.map(|key| key.secret))
        };
        let (status, listed) = model_probe(format!("{}/models", target.base_url), target.model, secret, self.lifetime.subscribe())
            .await.map_or((None, false), |(status, listed)| (Some(status), listed));
        Self::check_open(&self.state.lock().unwrap())?;
        Ok(native_frame(op, json!({ "reachable": listed, "statusCode": status, "modelListed": listed })))
    }

    fn cycle_folders(&self) -> Vec<CycleFolder> {
        self.state.lock().unwrap().store.folders().into_iter().filter_map(|folder| {
            let path = assert_bound_folder(&folder.path).ok()?;
            Some(cycle_folder(folder.id, path))
        }).collect()
    }

    async fn host_cli(&self, op: &str, built: &BuiltCommand) -> Result<InvokeResult, BridgeError> {
        let id = Uuid::new_v4().to_string();
        let cancel = self.lifetime.subscribe();
        {
            let mut runs = self.cli_runs.lock().unwrap();
            Self::check_open(&self.state.lock().unwrap())?;
            runs.insert(id.clone());
        }
        let _registration = PendingCli { runs: &self.cli_runs, id };
        Ok(invoke_cli(
            &self.cli, op, built, declared_timeout(get_contract(), op, 15_000), &self.session_dir,
            &HashMap::new(), Some(cancel), None::<fn(Value)>, None::<fn(StreamState, u32)>,
        ).await)
    }

    async fn artifact_operation(&self, op: &str, params: &Map<String, Value>, folder: &CycleFolder) -> Result<InvokeResult, BridgeError> {
        let cycle = param_str(params, "cycle");
        self.supervisor.check_owner(folder, cycle)?;
        let mut built = artifact_command(op, folder, &self.session_dir, cycle, params)?;
        let key = (folder.id.clone(), folder.token.clone(), cycle.to_string(), params.get("targetWriteSeq").and_then(Value::as_u64));
        match op {
            "cycle.rollback" => {
                let _reservation = self.supervisor.reserve_rollback(folder, cycle)?;
                let preview = {
                    let mut st = self.state.lock().unwrap();
                    checked_preview(st.rollback_previews.get(&key), params)?;
                    st.rollback_previews.remove(&key).expect("preview checked under lock")
                };
                built.argv.extend(["--preview-token".into(), preview.proof.clone()]);
                if let Some(resolutions) = params.get("resolutions").and_then(Value::as_object) {
                    let expected = rollback_expected(resolutions, Some(&preview))?;
                    built.argv.extend(["--resolutions-json".into(), serde_json::to_string(resolutions).unwrap(), "--expected-current-json".into(), serde_json::to_string(&expected).unwrap()]);
                }
                let mut result = self.host_cli(op, &built).await?;
                result.text.clear();
                Ok(result)
            }
            "cycle.rollbackPreview" => {
                // Prevent starts and concurrent apply while inspecting current filesystem state.
                let _reservation = self.supervisor.reserve_rollback(folder, cycle)?;
                self.state.lock().unwrap().rollback_previews.remove(&key);
                let mut result = self.host_cli(op, &built).await?;
                result.text.clear(); // The Python proof belongs to the native host only.
                if result.ok {
                    let hashes = rollback_hashes(&result.frames).ok_or_else(invalid_rewind_preview)?;
                    let frame = result.frames.iter_mut().find(|frame| frame["type"] == "cycle.rollbackPreview")
                        .ok_or_else(invalid_rewind_preview)?;
                    if frame["cycle"].as_str() != Some(cycle) || frame["targetWriteSeq"].as_u64() != key.3 {
                        return Err(invalid_rewind_preview());
                    }
                    let proof = frame["previewToken"].as_str().filter(|value| value.len() == 64 && value.bytes().all(|b| b.is_ascii_hexdigit()))
                        .ok_or_else(invalid_rewind_preview)?.to_owned();
                    let paths = frame["entries"].as_array().ok_or_else(invalid_rewind_preview)?.iter()
                        .map(|row| row["path"].as_str().filter(|p| safe_rel_path(p)).map(str::to_owned).ok_or_else(invalid_rewind_preview))
                        .collect::<Result<Vec<_>, _>>()?;
                    let public_id = Uuid::new_v4().to_string();
                    frame["previewToken"] = json!(public_id);
                    let mut st = self.state.lock().unwrap();
                    st.rollback_previews.retain(|_, p| p.expires_at > Instant::now());
                    if st.closing || st.store.folder(&folder.id).is_none() {
                        return Err(BridgeError::conflict("rollback_preview_stale", "workspace closed before rewind preview"));
                    }
                    st.rollback_previews.insert(key, RollbackPreview { expires_at: Instant::now() + ROLLBACK_PREVIEW_TTL, hashes, public_id, proof, paths });
                }
                Ok(result)
            }
            _ => self.host_cli(op, &built).await,
        }
    }

    async fn dispatch_cycle(&self, op: &str, params: &Map<String, Value>, folder: Option<CycleFolder>, stream_id: Option<&str>, cancel: Option<watch::Receiver<bool>>) -> Result<InvokeResult, BridgeError> {
        let bound = || folder.as_ref().ok_or_else(|| BridgeError::forbidden("folder_required", "a bound folder is required"));
        match op {
            "cycle.grant" => self.supervisor.grant(bound()?, params),
            "cycle.stopAll" => {
                let reason = params.get("reason").and_then(Value::as_str).unwrap_or("global_stop");
                let built = BuiltCommand {
                    argv: vec!["cycle".into(), "stop-all".into(), "--state-dir".into(), self.session_dir.to_string_lossy().into_owned(), "--reason".into(), reason.into(), "--json".into()],
                    stdin: None,
                };
                let (local, shared) = tokio::join!(self.supervisor.stop_all(reason), self.host_cli(op, &built));
                let mut shared = shared?;
                if local.is_empty() && !shared.ok {
                    return Ok(shared);
                }
                let mut seen = HashSet::new();
                let cycles: Vec<String> = local.into_iter().chain(shared.frames.iter().find(|f| f["type"] == "cycle.stopAll")
                    .and_then(|f| f["cycles"].as_array()).into_iter().flatten().filter_map(Value::as_str).map(str::to_owned))
                    .filter(|id| seen.insert(id.clone())).collect();
                shared.frames = vec![json!({ "type": "cycle.stopAll", "count": cycles.len(), "cycles": cycles })];
                shared.text.clear();
                Ok(shared)
            },
            "cycle.status" => {
                let folders = match folder { Some(folder) => vec![folder], None => self.cycle_folders() };
                self.supervisor.status(&folders, params.get("cycle").and_then(Value::as_str))
            }
            "cycle.start" | "cycle.follow" => self.cycle_stream(op, params, bound()?, stream_id, cancel).await,
            "cycle.steer" | "cycle.stop" | "cycle.answer" | "cycle.permission" | "cycle.planApprove" | "cycle.limitsUpdate" | "cycle.findingsTriage" => self.supervisor.forward(op, bound()?, params).await,
            "cycle.diff" | "cycle.rewindPoints" | "cycle.rollbackPreview" | "cycle.rollback" | "cycle.export" => self.artifact_operation(op, params, bound()?).await,
            "diagnostics.bundle" => self.diagnostics(folder, params.get("cycle").and_then(Value::as_str)),
            _ => Err(BridgeError::invalid_request("unknown_operation", "unsupported cycle operation")),
        }
    }

    async fn cycle_stream(&self, op: &str, params: &Map<String, Value>, folder: &CycleFolder, stream_id: Option<&str>, cancel: Option<watch::Receiver<bool>>) -> Result<InvokeResult, BridgeError> {
        let sid = stream_id.ok_or_else(|| BridgeError::invalid_request("invalid_request", "cycle operation requires stream.start"))?;
        let mut cancel = cancel.ok_or_else(|| BridgeError::protocol("stream_unavailable", "cycle stream has no cancellation handle"))?;
        if *cancel.borrow() {
            return Err(cancelled_local());
        }
        self.emit_event(BridgeEvent::State {
            stream_id: sid.into(), op: op.into(), state: StreamState::Starting, attempt: 1, exit_code: None, error: None,
        });
        let mut started_result = None;
        let cycle = if op == "cycle.start" {
            let (config, redactions) = self.cli_config(Some((&folder.id, folder.path.as_path())))?;
            let built = build_command(get_contract(), op, params, &BuildContext {
                config, key_file: None, known_hosts: None, workspace: Some(folder.path.to_string_lossy().into_owned()),
            })?;
            let launch = SidecarLaunch {
                executable: self.cli.clone(), argv: built.argv, env: build_child_env(&HashMap::new()),
                redact: Arc::new(move |value| redact_value(value, &redactions)),
            };
            let result = self.supervisor.start(folder.clone(), params, launch).await?;
            if !result.ok {
                return Ok(result);
            }
            let cycle = result.frames.iter().find_map(|frame| frame.get("cycle").and_then(Value::as_str))
                .ok_or_else(|| BridgeError::protocol("cycle_start_failed", "start did not return a cycle id"))?.to_string();
            for frame in &result.frames {
                self.emit_event(BridgeEvent::Frame { stream_id: sid.into(), op: op.into(), frame: frame.clone() });
            }
            started_result = Some(result);
            cycle
        } else {
            param_str(params, "cycle").into()
        };
        let after_seq = params.get("afterSeq").and_then(Value::as_u64);
        let mut follow = self.supervisor.subscribe_follow(folder, &cycle, after_seq)?;
        self.emit_event(BridgeEvent::State {
            stream_id: sid.into(), op: op.into(), state: StreamState::Running, attempt: 1, exit_code: None, error: None,
        });
        let mut stop_accepted = false;
        loop {
            let stop_requested = *cancel.borrow_and_update();
            if stop_requested && !stop_accepted {
                if op == "cycle.follow" {
                    return Err(cancelled_local()); // Follow cancellation only drops the subscription.
                }
                if !*self.lifetime.borrow() {
                    let stop = Map::from_iter([
                        ("cycle".into(), json!(cycle)), ("stopMode".into(), json!("graceful")),
                        ("stopTarget".into(), json!("cycle")), ("reason".into(), json!("stream_stop")),
                    ]);
                    let outcome = self.supervisor.forward("cycle.stop", folder, &stop).await;
                    stop_accepted = match &outcome {
                        Ok(result) => result.ok,
                        Err(error) => error.code == "cycle_terminal",
                    };
                    if !stop_accepted {
                        self.emit_event(BridgeEvent::Protocol {
                            stream_id: sid.into(), op: op.into(), message: "Stop was not acknowledged; still waiting for terminal cycle status".into(),
                        });
                    }
                }
            }
            tokio::select! {
                biased;
                changed = cancel.changed(), if !stop_accepted => {
                    if changed.is_err() { return Err(cancelled_local()); }
                }
                next = follow.next() => match next? {
                    Some(frame) if op == "cycle.follow" => {
                        // Replay belongs to this stream. Live events already travel once as global kind:cycle.
                        self.emit_event(BridgeEvent::Frame { stream_id: sid.into(), op: op.into(), frame });
                    }
                    Some(_) => {}
                    None => break,
                }
            }
        }
        if op == "cycle.start" {
            match follow.terminal_state() {
                Some("completed" | "stopped") => {}
                Some("error" | "crashed") => return Err(BridgeError::new(ErrorCategory::Unavailable, "cycle_failed", "Sidecar reported a terminal cycle error", None)),
                _ => return Err(BridgeError::protocol("cycle_terminal_missing", "Cycle stream closed without a terminal event")),
            }
        }
        Ok(started_result.unwrap_or_else(|| InvokeResult {
            ok: true, op: op.into(), exit_code: Some(0), frames: Vec::new(), text: String::new(), error: None,
        }))
    }

    fn diagnostics(&self, folder: Option<CycleFolder>, cycle: Option<&str>) -> Result<InvokeResult, BridgeError> {
        let folders = match folder { Some(folder) => vec![folder], None => self.cycle_folders() };
        let status = self.supervisor.status(&folders, cycle)?;
        let mut cycles = Vec::new();
        let mut provider_messages = Vec::new();
        for frame in &status.frames {
            let rows = if cycle.is_some() { std::slice::from_ref(frame) } else { frame.get("cycles").and_then(Value::as_array).map(Vec::as_slice).unwrap_or_default() };
            for row in rows {
                let Some(cycle) = row.get("cycle").and_then(Value::as_str) else { continue };
                let Some(folder) = folders.iter().find(|f| row.get("folderId").and_then(Value::as_str) == Some(f.id.as_str())) else { continue };
                let lines = self.supervisor.diagnostic_rows(folder, cycle).unwrap_or_default();
                provider_messages.push(json!({ "cycle": cycle, "lines": lines }));
                cycles.push(row.clone());
            }
        }
        let id = format!("diag-{}", Uuid::new_v4());
        let extra = self.state.lock().unwrap().password.clone().map(|pw| HashMap::from([("HARNESS_OWNER_PASSWORD".into(), pw)])).unwrap_or_default();
        let bundle = redact_value(json!({
            "version": 1, "id": id, "created_at": chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true),
            "platform": std::env::consts::OS, "cycles": cycles, "provider_messages": provider_messages,
        }), &extra);
        let body = serde_json::to_vec_pretty(&bundle).map_err(|_| BridgeError::protocol("diagnostics_write_failed", "failed to encode diagnostic bundle"))?;
        write_private_file(&self.session_dir.join("diagnostics").join(format!("{id}.json")), &body)
            .map_err(|_| BridgeError::protocol("diagnostics_write_failed", "failed to write diagnostic bundle"))?;
        Ok(native_frame("diagnostics.bundle", json!({ "id": id, "sizeBytes": body.len(), "redacted": true })))
    }

    pub async fn run_op(
        &self,
        op: &str,
        params: &Map<String, Value>,
        folder_id: Option<&str>,
        confirmation_id: Option<&str>,
        stream_id: Option<&str>,
        cancel_rx: Option<watch::Receiver<bool>>,
    ) -> Result<InvokeResult, BridgeError> {
        let contract = get_contract();
        let spec = contract.operations.get(op).ok_or_else(|| {
            BridgeError::invalid_request("unknown_operation", "operation is not allowlisted")
        })?;

        if spec.folder == "required" && folder_id.is_none() {
            return Err(BridgeError::forbidden(
                "folder_required",
                format!("{op}: a bound folder is required"),
            ));
        }
        if spec.folder == "none" && folder_id.is_some() {
            return Err(BridgeError::invalid_request(
                "invalid_request",
                format!("{op} does not accept folderId"),
            ));
        }

        validate_operation_params(contract, op, params)?;
        let staging_id = params.get("stagingId").and_then(Value::as_str);
        let has_native_model_consent = matches!(op, "model.save" | "model.test");

        let (folder_opt, bound_path_opt, apply_key) = {
            let mut st = self.state.lock().unwrap();
            Self::check_open(&st)?;
            let folder = match folder_id {
                Some(fid) => {
                    let f = st.store.folder(fid).ok_or_else(|| {
                        BridgeError::forbidden("unknown_folder", "folder is not bound to this shell")
                    })?;
                    Some(f)
                }
                None => None,
            };
            let bound = match &folder {
                Some(f) => Some(assert_bound_folder(&f.path)?),
                None => None,
            };

            if spec.confirmation.as_deref() == Some("native") && !has_native_model_consent {
                let Some(cid) = confirmation_id else {
                    return Err(BridgeError::forbidden(
                        "confirmation_required",
                        format!("{op}: native owner confirmation is required"),
                    ));
                };
                let rec = st.confirmations.get_mut(cid).ok_or_else(|| {
                    BridgeError::forbidden("confirmation_invalid", format!("{op}: confirmation missing"))
                })?;
                if rec.used
                    || rec.expires_at <= Instant::now()
                    || rec.op != op
                    || rec.folder_id.as_deref() != folder.as_ref().map(|f| f.id.as_str())
                    || rec.params_json != Self::canonical_json(params)
                {
                    st.confirmations.remove(cid);
                    return Err(BridgeError::forbidden(
                        "confirmation_invalid",
                        format!("{op}: confirmation expired, used, or mismatched"),
                    ));
                }
                rec.used = true;
                st.confirmations.remove(cid);
            }

            if let Some(req_grant) = spec.grant.as_deref().filter(|kind| *kind != "cycle") {
                let f = folder.as_ref().ok_or_else(|| {
                    BridgeError::forbidden("folder_required", "a bound folder is required")
                })?;
                if req_grant == "preview" {
                    // Consume single-use grant synchronously BEFORE spawn/await.
                    if !Self::has_grant_locked(&st, "preview", &f.id, staging_id) {
                        return Err(BridgeError::forbidden(
                            "grant_missing",
                            "no preview grant for this folder; run sync.preview first",
                        ));
                    }
                    st.grants
                        .remove(&Self::grant_key("preview", &f.id, staging_id));
                } else if !Self::has_grant_locked(&st, req_grant, &f.id, staging_id) {
                    return Err(BridgeError::forbidden(
                        "grant_missing",
                        format!("no {req_grant} grant for this folder; run the preceding step first"),
                    ));
                }
            }

            if op == "cycle.rollback" {
                if let Some(res_map) = params.get("resolutions").and_then(Value::as_object) {
                    for k in res_map.keys() {
                        if !safe_rel_path(k) {
                            return Err(BridgeError::forbidden(
                                "invalid_param",
                                format!("unsafe path in resolutions: {k}"),
                            ));
                        }
                    }
                }
            }

            let apply_key = if let Some(f) = &folder {
                if op == "sync.apply" {
                    let k = format!("{}:{}", f.id, staging_id.unwrap_or(""));
                    if st.applying.contains(&k) {
                        return Err(BridgeError::conflict(
                            "apply_in_flight",
                            "another apply of this staging is already running",
                        ));
                    }
                    st.applying.insert(k.clone());
                    Some(k)
                } else {
                    None
                }
            } else {
                None
            };

            (folder, bound, apply_key)
        };

        let result = async {
            if matches!(spec.transport.as_deref(), Some("host" | "sidecar")) {
                if op.starts_with("model.") {
                    return self.model_operation(op, params).await;
                }
                if op.starts_with("cycle.") || op == "diagnostics.bundle" {
                    let folder = folder_opt.as_ref().zip(bound_path_opt.as_ref()).map(|(f, path)| cycle_folder(f.id.clone(), path.clone()));
                    return self.dispatch_cycle(op, params, folder, stream_id, cancel_rx).await;
                }
                let built = workspace_command(op, bound_path_opt.as_deref(), &self.session_dir, params)?;
                return self.host_cli(op, &built).await;
            }

            let (config, redactions) = self.cli_config(folder_opt.as_ref().zip(bound_path_opt.as_deref()).map(|(f, path)| (f.id.as_str(), path)))?;
            let ctx = BuildContext {
                config,
                key_file: Self::existing_file(&self.key_file, true)?,
                known_hosts: Self::existing_file(&self.known_hosts, false)?,
                workspace: bound_path_opt
                    .as_ref()
                    .map(|p| p.to_string_lossy().into_owned()),
            };
            let built = build_command(contract, op, params, &ctx)?;
            let mut env = HashMap::new();
            if Self::op_uses_owner_password(op) {
                if let Some(pw) = redactions.get("HARNESS_OWNER_PASSWORD") {
                    env.insert("HARNESS_OWNER_PASSWORD".to_string(), pw.clone());
                }
            }
            if folder_id.is_some() && spec.reset_cursor {
                if let Some(tid) = params.get("taskId").and_then(Value::as_str) {
                    clear_task_cursor(&self.session_dir, tid);
                }
            }
            let cwd = bound_path_opt.unwrap_or_else(|| self.session_dir.clone());

            let emit_clone = self.emit.clone();
            let sid_owned = stream_id.map(str::to_string);
            let op_owned = op.to_string();

            let on_frame = sid_owned.as_ref().map(|sid| {
                let emit = emit_clone.clone();
                let sid = sid.clone();
                let op_name = op_owned.clone();
                let redactions = &redactions;
                move |frame: Value| {
                    if let Some(cb) = &emit {
                        cb(BridgeEvent::Frame {
                            stream_id: sid.clone(),
                            op: op_name.clone(),
                            frame: redact_value(frame, redactions),
                        });
                    }
                }
            });

            let on_state = sid_owned.as_ref().map(|sid| {
                let emit = emit_clone.clone();
                let sid = sid.clone();
                let op_name = op_owned.clone();
                move |state: StreamState, attempt: u32| {
                    if let Some(cb) = &emit {
                        cb(BridgeEvent::State {
                            stream_id: sid.clone(),
                            op: op_name.clone(),
                            state,
                            attempt,
                            exit_code: None,
                            error: None,
                        });
                    }
                }
            });

            let id = Uuid::new_v4().to_string();
            let cancel_rx = cancel_rx.unwrap_or_else(|| self.lifetime.subscribe());
            {
                let mut runs = self.cli_runs.lock().unwrap();
                Self::check_open(&self.state.lock().unwrap())?;
                runs.insert(id.clone());
            }
            let _registration = PendingCli { runs: &self.cli_runs, id };
            let mut res = invoke_cli(
                &self.cli,
                op,
                &built,
                declared_timeout(contract, op, 120_000),
                &cwd,
                &env,
                Some(cancel_rx),
                on_frame,
                on_state,
            )
            .await;
            res.frames = res.frames.into_iter().map(|frame| redact_value(frame, &redactions)).collect();
            res.text = redact_with_env(&res.text, &redactions);
            if let Some(error) = &mut res.error {
                error.message = redact_with_env(&error.message, &redactions);
            }

            if let Some(f) = &folder_opt {
                let mut st = self.state.lock().unwrap();
                if res.ok {
                    if let Some(issued) = &spec.issues_grant {
                        if issued != "cycle" {
                            if let Some(ttl_ms) = contract.grants.get(issued).map(|g| g.ttl_ms) {
                                if ttl_ms > 0 {
                                    st.grants.insert(
                                        Self::grant_key(issued, &f.id, staging_id),
                                        Instant::now() + Duration::from_millis(ttl_ms),
                                    );
                                }
                            }
                        }
                    }
                }
            }
            Ok(res)
        }
        .await;

        if let Some(k) = apply_key {
            let mut st = self.state.lock().unwrap();
            st.applying.remove(&k);
        }

        result
    }

    pub async fn shutdown(&self, timeout_ms: u64) {
        let txs: Vec<watch::Sender<bool>> = {
            let mut st = self.state.lock().unwrap();
            if st.closing {
                return;
            }
            st.closing = true;
            let list = st.streams.values().cloned().collect();
            st.password = None;
            st.model_pick = None;
            st.fallback_model_pick = None;
            st.grants.clear();
            st.confirmations.clear();
            st.rollback_previews.clear();
            list
        };
        self.lifetime.send_replace(true);
        for tx in txs {
            tx.send_replace(true);
        }
        self.supervisor.close().await;
        let deadline = Instant::now() + Duration::from_millis(timeout_ms);
        loop {
            if self.cli_runs.lock().unwrap().is_empty() && self.state.lock().unwrap().streams.is_empty() {
                break;
            }
            if Instant::now() >= deadline {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        self.emit_event(BridgeEvent::Shutdown {
            reason: "close".to_string(),
        });
    }

    pub async fn handle(self: &Arc<Self>, req: RpcRequest) -> Result<Value, BridgeError> {
        Self::check_open(&self.state.lock().unwrap())?;
        match req {
            RpcRequest::AppInfo => Ok(serde_json::to_value(self.app_info()).unwrap()),
            RpcRequest::FolderChoose => {
                let res = self.select_directory().await?;
                Ok(serde_json::to_value(res).unwrap())
            }
            RpcRequest::FolderList => Ok(serde_json::to_value(self.list_folders()).unwrap()),
            RpcRequest::FolderForget { folder_id } => {
                Ok(Value::Bool(self.forget_folder(&folder_id)))
            }
            RpcRequest::AuthRequestUnlock => {
                let Some(unlock_fn) = &self.unlock else {
                    return Err(BridgeError::new(
                        crate::ipc::ErrorCategory::Unavailable,
                        "unlock_unavailable",
                        "native unlock prompt is not configured",
                        None,
                    ));
                };
                let revision = {
                    let mut st = self.state.lock().unwrap();
                    st.unlock_revision = st.unlock_revision.wrapping_add(1);
                    st.unlock_revision
                };
                let entered = unlock_fn().await;
                let mut st = self.state.lock().unwrap();
                Self::check_open(&st)?;
                if revision == st.unlock_revision {
                    if let Some(pw) = entered.filter(|pw| !pw.is_empty() && pw.len() <= MAX_PASSWORD_BYTES && !pw.contains('\0')) {
                        st.password = Some(pw);
                    }
                }
                Ok(json!({ "passwordSet": st.password.is_some() }))
            }
            RpcRequest::AuthClear => {
                self.clear_password();
                Ok(serde_json::to_value(self.auth_state()).unwrap())
            }
            RpcRequest::AuthState => Ok(serde_json::to_value(self.auth_state()).unwrap()),
            RpcRequest::ConfirmRequest {
                op,
                params,
                folder_id,
            } => {
                if matches!(op.as_str(), "model.save" | "model.test") {
                    return Ok(json!({ "confirmed": false })); // Model consent is captured on the actual operation.
                }
                let Some(confirm_fn) = &self.confirm else {
                    return Ok(json!({ "confirmed": false }));
                };
                let folder = match &folder_id {
                    Some(id) => {
                        let f = self.state.lock().unwrap().store.folder(id)
                            .ok_or_else(|| BridgeError::forbidden("unknown_folder", "folder is not bound to this shell"))?;
                        Some(assert_bound_folder(&f.path)?)
                    }
                    None => None,
                };
                let summary = if op == "cycle.rollback" {
                    let path = folder.ok_or_else(|| BridgeError::forbidden("folder_required", "choose a bound workspace"))?;
                    let folder = cycle_folder(folder_id.clone().expect("bound path has an ID"), path);
                    let cycle = param_str(&params, "cycle");
                    self.supervisor.check_owner(&folder, cycle)?;
                    let seq = params.get("targetWriteSeq").and_then(Value::as_u64);
                    let key = (folder.id, folder.token, cycle.into(), seq);
                    let st = self.state.lock().unwrap();
                    let preview = checked_preview(st.rollback_previews.get(&key), &params)?;
                    let target = seq.map_or_else(|| "unknown".into(), |n| if n == 0 { "before cycle".into() } else { format!("after write #{n}") });
                    let mut paths = preview.paths.iter().take(12).cloned().collect::<Vec<_>>().join("\n");
                    if preview.paths.len() > 12 { paths.push_str(&format!("\n… and {} more", preview.paths.len() - 12)); }
                    format!("Restore cycle {cycle}, {target}, in {}?\n{paths}", folder.path.display())
                } else {
                    match folder {
                        Some(path) => format!("Confirm {op} on {}", path.display()),
                        None => format!("Confirm {op}"),
                    }
                };
                let ok = confirm_fn(op.clone(), summary).await;
                let mut st = self.state.lock().unwrap();
                Self::check_open(&st)?;
                if !ok || folder_id.as_ref().is_some_and(|id| st.store.folder(id).is_none()) {
                    return Ok(json!({ "confirmed": false }));
                }
                let id = Uuid::new_v4().to_string();
                st.confirmations.retain(|_, r| r.expires_at > Instant::now());
                st.confirmations.insert(
                    id.clone(),
                    ConfirmationRecord {
                        op,
                        folder_id,
                        params_json: Self::canonical_json(&params),
                        expires_at: Instant::now() + Duration::from_secs(120),
                        used: false,
                    },
                );
                Ok(json!({ "confirmed": true, "confirmationId": id }))
            }
            RpcRequest::Invoke {
                op,
                params,
                folder_id,
                confirmation_id,
                ..
            } => {
                let res = self
                    .run_op(
                        &op,
                        &params,
                        folder_id.as_deref(),
                        confirmation_id.as_deref(),
                        None,
                        None,
                    )
                    .await?;
                Ok(serde_json::to_value(res).unwrap())
            }
            RpcRequest::StreamStart {
                op,
                params,
                folder_id,
                confirmation_id,
                ..
            } => {
                let contract = get_contract();
                if let Some(spec) = contract.operations.get(&op) {
                    if spec.folder == "required" && folder_id.is_none() {
                        return Err(BridgeError::forbidden(
                            "folder_required",
                            format!("{op}: a bound folder is required"),
                        ));
                    }
                }
                if let Some(fid) = &folder_id {
                    let st = self.state.lock().unwrap();
                    if st.store.folder(fid).is_none() {
                        return Err(BridgeError::forbidden(
                            "unknown_folder",
                            "folder is not bound to this shell",
                        ));
                    }
                }
                let stream_id = Uuid::new_v4().to_string();
                let (cancel_tx, cancel_rx) = watch::channel(false);
                {
                    let mut st = self.state.lock().unwrap();
                    Self::check_open(&st)?;
                    st.streams.insert(stream_id.clone(), cancel_tx);
                }
                let bridge = Arc::clone(self);
                let sid = stream_id.clone();
                tokio::spawn(async move {
                    let res = bridge
                        .run_op(
                            &op,
                            &params,
                            folder_id.as_deref(),
                            confirmation_id.as_deref(),
                            Some(&sid),
                            Some(cancel_rx),
                        )
                        .await;
                    match res {
                        Ok(result) => {
                            let state = if result
                                .error
                                .as_ref()
                                .map(|e| e.code == "cancelled_local")
                                .unwrap_or(false)
                            {
                                StreamState::CancelledLocal
                            } else if result.ok {
                                StreamState::Ended
                            } else {
                                StreamState::Failed
                            };
                            bridge.emit_event(BridgeEvent::State {
                                stream_id: sid.clone(),
                                op,
                                state,
                                attempt: 1,
                                exit_code: result.exit_code,
                                error: result.error,
                            });
                        }
                        Err(mut err) => {
                            err.message = redact_with_env(&err.message, &HashMap::new());
                            let state = if err.code == "cancelled_local" { StreamState::CancelledLocal } else { StreamState::Failed };
                            bridge.emit_event(BridgeEvent::State {
                                stream_id: sid.clone(),
                                op,
                                state,
                                attempt: 1,
                                exit_code: err.exit_code,
                                error: Some(err),
                            });
                        }
                    }
                    let mut st = bridge.state.lock().unwrap();
                    st.streams.remove(&sid);
                });
                Ok(json!({ "streamId": stream_id }))
            }
            RpcRequest::StreamStop { stream_id } => {
                let tx = self.state.lock().unwrap().streams.get(&stream_id).cloned();
                if let Some(tx) = tx {
                    tx.send_replace(true);
                    Ok(json!({ "status": "stopped" }))
                } else {
                    Ok(json!({ "status": "not_found" }))
                }
            }
            RpcRequest::FlowUpload { folder_id } => {
                self.start_flow(FlowStart::Upload { folder_id })
            }
            RpcRequest::FlowDownload { folder_id, staging_id, run_id } => {
                self.start_flow(FlowStart::Download { folder_id, staging_id, run_id })
            }
            RpcRequest::FlowRun { folder_id, command_id, prompt } => {
                self.start_flow(FlowStart::Run {
                    folder_id,
                    command_id: (!command_id.is_empty()).then_some(command_id),
                    prompt: (!prompt.is_empty()).then_some(prompt),
                })
            }
        }
    }

    pub async fn rpc(self: &Arc<Self>, raw: Value) -> Value {
        let contract = get_contract();
        let req = match parse_request(&raw, contract) {
            Ok(r) => r,
            Err(err) => return json!({ "ok": false, "error": err }),
        };
        match self.handle(req).await {
            Ok(data) => json!({ "ok": true, "data": data }),
            Err(mut err) => {
                err.message = redact_with_env(&err.message, &HashMap::new());
                json!({ "ok": false, "error": err })
            }
        }
    }

    fn start_flow(self: &Arc<Self>, spec: FlowStart) -> Result<Value, BridgeError> {
        let folder_id = match &spec {
            FlowStart::Upload { folder_id }
            | FlowStart::Download { folder_id, .. }
            | FlowStart::Run { folder_id, .. } => folder_id.clone(),
        };
        {
            let st = self.state.lock().unwrap();
            Self::check_open(&st)?;
            if st.store.folder(&folder_id).is_none() {
                return Err(BridgeError::forbidden("unknown_folder", "folder is not bound to this shell"));
            }
        }
        let flow_id = Uuid::new_v4().to_string();
        let bridge = Arc::clone(self);
        let fid = flow_id.clone();
        tokio::spawn(async move {
            bridge.execute_flow(&fid, spec).await;
        });
        Ok(json!({ "flowId": flow_id }))
    }

    fn flow_progress(
        &self,
        flow_id: &str,
        flow: FlowName,
        step: &str,
        state: FlowStepState,
        frame: Option<Value>,
        error: Option<BridgeError>,
    ) {
        self.emit_event(BridgeEvent::Progress {
            flow_id: flow_id.to_string(),
            flow,
            step: step.to_string(),
            state,
            frame,
            error,
        });
    }

    async fn flow_step(
        &self,
        flow_id: &str,
        flow: FlowName,
        op: &str,
        params: &Map<String, Value>,
        folder_id: &str,
        confirmation_id: Option<&str>,
    ) -> Result<InvokeResult, BridgeError> {
        self.flow_progress(flow_id, flow.clone(), op, FlowStepState::Running, None, None);
        let result = self.run_op(op, params, Some(folder_id), confirmation_id, None, None).await?;
        let state = if result.ok { FlowStepState::Done } else { FlowStepState::Failed };
        self.flow_progress(
            flow_id,
            flow,
            op,
            state,
            result.frames.first().cloned(),
            result.error.clone(),
        );
        Ok(result)
    }

    async fn execute_flow(&self, flow_id: &str, spec: FlowStart) {
        let flow = spec.flow_name();
        let fail = |error: Option<BridgeError>| {
            let err = error.unwrap_or_else(|| BridgeError::protocol("flow_failed", "flow did not complete"));
            self.flow_progress(flow_id, flow.clone(), "complete", FlowStepState::Failed, None, Some(err));
        };
        let outcome: Result<(), BridgeError> = async {
            match spec {
                FlowStart::Upload { folder_id } => {
                    let preview = self.flow_step(flow_id, flow.clone(), "sync.preview", &Map::new(), &folder_id, None).await?;
                    if !preview.ok {
                        return Err(preview.error.unwrap_or_else(|| BridgeError::protocol("flow_failed", "flow did not complete")));
                    }
                    if !Self::has_grant_locked(&self.state.lock().unwrap(), "preview", &folder_id, None) {
                        return Err(BridgeError::forbidden("grant_missing", "preview did not issue a grant"));
                    }
                    let upload = self.flow_step(flow_id, flow.clone(), "sync.upload", &Map::new(), &folder_id, None).await?;
                    if !upload.ok {
                        return Err(upload.error.unwrap_or_else(|| BridgeError::protocol("flow_failed", "flow did not complete")));
                    }
                }
                FlowStart::Run { folder_id, command_id, prompt } => {
                    let preview = self.flow_step(flow_id, flow.clone(), "sync.preview", &Map::new(), &folder_id, None).await?;
                    if !preview.ok {
                        return Err(preview.error.unwrap_or_else(|| BridgeError::protocol("flow_failed", "flow did not complete")));
                    }
                    if !Self::has_grant_locked(&self.state.lock().unwrap(), "preview", &folder_id, None) {
                        return Err(BridgeError::forbidden("grant_missing", "preview did not issue a grant"));
                    }
                    let mut params = Map::new();
                    if let Some(cid) = command_id {
                        params.insert("commandId".into(), Value::String(cid));
                    }
                    if let Some(p) = prompt {
                        params.insert("prompt".into(), Value::String(p));
                    }
                    let run = self.flow_step(flow_id, flow.clone(), "task.run", &params, &folder_id, None).await?;
                    if !run.ok {
                        return Err(run.error.unwrap_or_else(|| BridgeError::protocol("flow_failed", "flow did not complete")));
                    }
                }
                FlowStart::Download { folder_id, staging_id, run_id } => {
                    let mut download_params = Map::new();
                    download_params.insert("stagingId".into(), Value::String(staging_id.clone()));
                    download_params.insert("runId".into(), Value::String(run_id));
                    let needs_confirm = get_contract()
                        .operations
                        .get("sync.download")
                        .and_then(|s| s.confirmation.as_deref())
                        == Some("native");
                    let conf_id = if needs_confirm {
                        let summary = format!("Download staging {staging_id}");
                        let confirmed = match &self.confirm {
                            Some(confirm_fn) => confirm_fn("sync.download".into(), summary).await,
                            None => false,
                        };
                        if !confirmed {
                            return Err(BridgeError::forbidden("confirmation_required", "owner declined download"));
                        }
                        let cid = Uuid::new_v4().to_string();
                        let mut st = self.state.lock().unwrap();
                        Self::check_open(&st)?;
                        st.confirmations.retain(|_, r| r.expires_at > Instant::now());
                        st.confirmations.insert(
                            cid.clone(),
                            ConfirmationRecord {
                                op: "sync.download".into(),
                                folder_id: Some(folder_id.clone()),
                                params_json: Self::canonical_json(&download_params),
                                expires_at: Instant::now() + Duration::from_secs(120),
                                used: false,
                            },
                        );
                        Some(cid)
                    } else {
                        None
                    };
                    let dl = self
                        .flow_step(flow_id, flow.clone(), "sync.download", &download_params, &folder_id, conf_id.as_deref())
                        .await?;
                    if !dl.ok {
                        return Err(dl.error.unwrap_or_else(|| BridgeError::protocol("flow_failed", "flow did not complete")));
                    }
                    let mut diff_params = Map::new();
                    diff_params.insert("stagingId".into(), Value::String(staging_id));
                    let diff = self.flow_step(flow_id, flow.clone(), "sync.diff", &diff_params, &folder_id, None).await?;
                    if !diff.ok {
                        return Err(diff.error.unwrap_or_else(|| BridgeError::protocol("flow_failed", "flow did not complete")));
                    }
                }
            }
            Ok(())
        }
        .await;
        match outcome {
            Ok(()) => self.flow_progress(flow_id, flow, "complete", FlowStepState::Done, None, None),
            Err(err) => fail(Some(err)),
        }
    }
}

enum FlowStart {
    Upload { folder_id: String },
    Download { folder_id: String, staging_id: String, run_id: String },
    Run { folder_id: String, command_id: Option<String>, prompt: Option<String> },
}

impl FlowStart {
    fn flow_name(&self) -> FlowName {
        match self {
            Self::Upload { .. } => FlowName::Upload,
            Self::Download { .. } => FlowName::Download,
            Self::Run { .. } => FlowName::Run,
        }
    }
}

fn cancelled_local() -> BridgeError {
    BridgeError::new(ErrorCategory::Interrupted, "cancelled_local", "stream cancelled locally", None)
}

fn cycle_folder(id: String, path: PathBuf) -> CycleFolder {
    use sha2::{Digest, Sha256};
    let digest = Sha256::digest(path.to_string_lossy().as_bytes());
    let hex: String = digest.iter().take(8).map(|b| format!("{b:02x}")).collect();
    let token = format!("sha256:{hex}");
    CycleFolder { id, path, token }
}

fn native_frame(op: &str, mut fields: Value) -> InvokeResult {
    fields["type"] = json!(op);
    InvokeResult { ok: true, op: op.into(), exit_code: Some(0), frames: vec![fields], text: String::new(), error: None }
}

fn model_summary(profile: &ModelProfile, configured: bool, session_dir: &Path) -> Value {
    let mut map = serde_json::Map::new();
    map.insert("baseUrl".into(), json!(profile.base_url));
    map.insert("model".into(), json!(profile.model));
    map.insert("hasKeyFile".into(), json!(profile.key_file.is_some()));
    map.insert("configured".into(), json!(configured));
    map.insert("keyFileName".into(), json!(profile.key_file.as_deref().filter(|path| !path.starts_with(session_dir.join("model-credentials"))).and_then(Path::file_name).and_then(|s| s.to_str())));
    if let Some(fb_url) = &profile.fallback_base_url {
        map.insert("fallbackBaseUrl".into(), json!(fb_url));
    }
    if let Some(fb_model) = &profile.fallback_model {
        map.insert("fallbackModel".into(), json!(fb_model));
    }
    map.insert("hasFallbackKeyFile".into(), json!(profile.fallback_key_file.is_some()));
    if let Some(wait) = profile.wait_window_s {
        map.insert("waitWindowS".into(), json!(wait));
    }
    Value::Object(map)
}

fn param_str<'a>(params: &'a Map<String, Value>, name: &str) -> &'a str {
    params.get(name).and_then(Value::as_str).unwrap_or_default()
}

fn artifact_command(op: &str, folder: &CycleFolder, session_dir: &Path, cycle: &str, params: &Map<String, Value>) -> Result<BuiltCommand, BridgeError> {
    let sub = match op {
        "cycle.diff" => "diff",
        "cycle.rewindPoints" => "rewind-points",
        "cycle.rollback" | "cycle.rollbackPreview" => "rollback",
        "cycle.export" => "export",
        _ => return Err(BridgeError::invalid_request("unknown_operation", "unsupported artifact operation")),
    };
    let mut argv = vec!["cycle".into(), sub.into(), "--workspace".into(), folder.path.to_string_lossy().into_owned(), "--state-dir".into(), session_dir.to_string_lossy().into_owned(), "--cycle".into(), cycle.into(), "--json".into()];
    if op == "cycle.rollback" {
        argv.push("--apply".into());
    }
    if let Some(seq) = params.get("targetWriteSeq").and_then(Value::as_u64) {
        argv.extend(["--target-write-seq".into(), seq.to_string()]);
    }
    if op == "cycle.export" {
        let format = param_str(params, "exportFormat");
        let dir = session_dir.join("exports");
        create_private_dir(&dir).map_err(|_| BridgeError::protocol("export_write_failed", "failed to create export directory"))?;
        let ext = if format == "json" { "json" } else { "md" };
        let name = format!("{cycle}-{}.{ext}", &Uuid::new_v4().to_string()[..8]);
        argv.extend(["--format".into(), format.into(), "--output".into(), dir.join(name).to_string_lossy().into_owned()]);
    }
    Ok(BuiltCommand { argv, stdin: None })
}

fn workspace_command(op: &str, workspace: Option<&Path>, session_dir: &Path, params: &Map<String, Value>) -> Result<BuiltCommand, BridgeError> {
    let sub = match op {
        "workspace.settings" => "settings",
        "commands.list" => "commands-list",
        "commands.preview" => "commands-preview",
        "roles.save" => "roles-save",
        "mcp.testConnection" => "mcp-test",
        _ => return Err(BridgeError::invalid_request("unknown_operation", "unsupported desktop workspace operation")),
    };
    let path = workspace.ok_or_else(|| BridgeError::invalid_request("folder_required", "choose a workspace before using this operation"))?;
    let mut argv = vec!["desktop-workspace".into(), sub.into(), "--workspace".into(), path.to_string_lossy().into_owned()];
    let stdin = match op {
        "workspace.settings" => {
            argv.extend(["--section".into(), param_str(params, "settingsSection").into(), "--state-dir".into(), session_dir.to_string_lossy().into_owned()]);
            None
        }
        "commands.preview" => {
            argv.push(format!("--name={}", param_str(params, "commandName")));
            Some(param_str(params, "argsText").into())
        }
        "roles.save" => {
            argv.push(format!("--name={}", param_str(params, "role")));
            Some(param_str(params, "roleMarkdown").into())
        }
        "mcp.testConnection" => {
            argv.extend([format!("--name={}", param_str(params, "serverName")), "--approved".into()]);
            None
        }
        _ => None,
    };
    Ok(BuiltCommand { argv, stdin })
}

fn invalid_rewind_preview() -> BridgeError {
    BridgeError::protocol("invalid_rollback_preview", "engine did not return a verified rewind preview")
}

fn checked_preview<'a>(preview: Option<&'a RollbackPreview>, params: &Map<String, Value>) -> Result<&'a RollbackPreview, BridgeError> {
    preview.filter(|p| p.expires_at > Instant::now() && Some(p.public_id.as_str()) == params.get("previewToken").and_then(Value::as_str))
        .ok_or_else(|| BridgeError::conflict("rollback_preview_required", "preview this cycle and write sequence again before applying"))
}

fn rollback_hashes(frames: &[Value]) -> Option<Map<String, Value>> {
    let frame = frames.iter().find(|f| f.get("type").and_then(Value::as_str) == Some("cycle.rollbackPreview"))?;
    let mut hashes = Map::new();
    for row in frame.get("entries")?.as_array()? {
        if row.get("status").and_then(Value::as_str) != Some("unsafe") {
            continue;
        }
        if let (Some(path), Some(hash)) = (row.get("path").and_then(Value::as_str), row.get("current_sha256")) {
            let valid_hash = hash.is_null() || hash.as_str().is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()));
            if safe_rel_path(path) && valid_hash {
                hashes.insert(path.into(), hash.clone());
            }
        }
    }
    Some(hashes)
}

fn rollback_expected(resolutions: &Map<String, Value>, preview: Option<&RollbackPreview>) -> Result<Map<String, Value>, BridgeError> {
    let mut hashes = Map::new();
    for (path, action) in resolutions {
        if action.as_str() != Some("revert_agent") {
            continue;
        }
        let hash = preview.filter(|p| p.expires_at > Instant::now()).and_then(|p| p.hashes.get(path)).ok_or_else(|| {
            BridgeError::conflict("rollback_preview_required", "preview the current conflict before choosing to revert it")
        })?;
        hashes.insert(path.clone(), hash.clone());
    }
    Ok(hashes)
}

fn catalog_contains_model(body: &[u8], model: &str) -> bool {
    let Ok(catalog) = serde_json::from_slice::<Value>(body) else { return false };
    catalog.get("data").and_then(Value::as_array).is_some_and(|entries| {
        entries.iter().any(|entry| entry.get("id").and_then(Value::as_str) == Some(model))
    })
}

#[cfg(target_os = "linux")]
async fn model_probe(url: String, model: String, secret: Option<String>, mut shutdown: watch::Receiver<bool>) -> Option<(u32, bool)> {
    use soup::prelude::*;
    if *shutdown.borrow() {
        return None;
    }
    let cancellation = soup::gio::Cancellable::new();
    let interrupt = cancellation.clone();
    let mut request = tokio::task::spawn_blocking(move || {
        let session = soup::Session::new();
        session.set_timeout(MODEL_TEST_TIMEOUT.as_secs() as u32);
        session.set_proxy_resolver(None::<&soup::gio::ProxyResolver>);
        let message = soup::Message::new("GET", &url).ok()?;
        message.set_flags(soup::MessageFlags::NO_REDIRECT);
        if let Some(secret) = secret {
            message.request_headers()?.replace("Authorization", &format!("Bearer {secret}"));
        }
        let stream = session.send(&message, Some(&cancellation)).ok()?;
        let status = message.property::<u32>("status-code");
        if !(200..300).contains(&status) {
            return Some((status, false));
        }
        let mut body = Vec::new();
        loop {
            let Ok(chunk) = stream.read_bytes(16384, Some(&cancellation)) else { return Some((status, false)) };
            if chunk.is_empty() {
                break;
            }
            if body.len() + chunk.len() > MAX_MODEL_CATALOG_BYTES {
                return Some((status, false));
            }
            body.extend_from_slice(chunk.as_ref());
        }
        Some((status, catalog_contains_model(&body, &model)))
    });
    tokio::select! {
        biased;
        _ = async { let _ = shutdown.wait_for(|v| *v).await; } => { interrupt.cancel(); None }
        _ = tokio::time::sleep(MODEL_TEST_TIMEOUT) => { interrupt.cancel(); None }
        status = &mut request => status.ok().flatten(),
    }
}

#[cfg(not(target_os = "linux"))]
async fn model_probe(url: String, model: String, secret: Option<String>, mut shutdown: watch::Receiver<bool>) -> Option<(u32, bool)> {
    use tokio::io::AsyncWriteExt;
    if *shutdown.borrow() {
        return None;
    }
    let mut cmd = tokio::process::Command::new("curl");
    cmd.args(["-q", "-sS", "-w", "%{http_code}", "--max-time", "10", "--max-filesize", "4194304", "-K", "-", &url])
        .kill_on_drop(true)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null());
    let mut child = cmd.spawn().ok()?;
    if let Some(mut stdin) = child.stdin.take() {
        if let Some(key) = secret.as_deref() {
            let line = format!("header = \"Authorization: Bearer {}\"\n", key.replace('\\', "\\\\").replace('"', "\\\""));
            let _ = stdin.write_all(line.as_bytes()).await;
        }
        let _ = stdin.shutdown().await;
    }
    tokio::select! {
        biased;
        _ = async { let _ = shutdown.wait_for(|v| *v).await; } => None,
        _ = tokio::time::sleep(MODEL_TEST_TIMEOUT) => None,
        out = child.wait_with_output() => {
            let output = out.ok()?;
            if !output.status.success() {
                return None;
            }
            let split = output.stdout.len().checked_sub(3)?;
            let (body, code) = output.stdout.split_at(split);
            let status = std::str::from_utf8(code).ok()?.parse::<u32>().ok().filter(|&c| c > 0)?;
            let listed = (200..300).contains(&status) && body.len() <= MAX_MODEL_CATALOG_BYTES && catalog_contains_model(body, &model);
            Some((status, listed))
        }
    }
}
