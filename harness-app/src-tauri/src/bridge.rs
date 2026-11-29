use std::collections::{HashMap, HashSet};
use std::fs;
use std::future::Future;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Map, Value};
use uuid::Uuid;

use crate::contract::{build_command, get_contract, BuildContext};
use crate::guard::assert_bound_folder;
use crate::ipc::{
    parse_request, AppInfo, AuthState, BridgeError, BridgeEvent, FlowName, FlowStepState,
    FolderDto, InvokeResult, RpcRequest, StreamState,
};
use crate::runner::{declared_timeout, invoke_cli};
use crate::store::{clear_task_cursor, FolderRecord, ShellStore};

pub type EventEmitter = Arc<dyn Fn(BridgeEvent) + Send + Sync>;
pub type FolderPicker =
    Arc<dyn Fn() -> Pin<Box<dyn Future<Output = Option<String>> + Send>> + Send + Sync>;

pub struct BridgeOptions {
    pub cli: String,
    pub session_dir: PathBuf,
    pub owner_api_base: String,
    pub store_file: PathBuf,
    pub key_file: Option<String>,
    pub known_hosts: Option<String>,
    pub version: String,
    pub picker: FolderPicker,
    pub emit: Option<EventEmitter>,
}

struct BridgeState {
    store: ShellStore,
    password: Option<String>,
    streams: HashMap<String, String>,
    grants: HashMap<String, Instant>,
    applying: HashSet<String>,
}

pub struct LocalFolderBridge {
    cli: String,
    session_dir: PathBuf,
    owner_api_base: String,
    key_file: Option<String>,
    known_hosts: Option<String>,
    version: String,
    picker: FolderPicker,
    emit: Option<EventEmitter>,
    state: Mutex<BridgeState>,
}

impl LocalFolderBridge {
    pub fn new(opts: BridgeOptions) -> Arc<Self> {
        let _ = fs::create_dir_all(&opts.session_dir);
        let _ = fs::set_permissions(&opts.session_dir, fs::Permissions::from_mode(0o700));
        let store = ShellStore::new(opts.store_file);
        Arc::new(Self {
            cli: opts.cli,
            session_dir: opts.session_dir,
            owner_api_base: opts.owner_api_base,
            key_file: opts.key_file,
            known_hosts: opts.known_hosts,
            version: opts.version,
            picker: opts.picker,
            emit: opts.emit,
            state: Mutex::new(BridgeState {
                store,
                password: None,
                streams: HashMap::new(),
                grants: HashMap::new(),
                applying: HashSet::new(),
            }),
        })
    }

    fn emit_event(&self, ev: BridgeEvent) {
        if let Some(cb) = &self.emit {
            cb(ev);
        }
    }

    pub fn app_info(&self) -> AppInfo {
        let contract = get_contract();
        let ops: Vec<String> = contract.operations.keys().cloned().collect();
        let profile = if self.key_file.is_some() && self.known_hosts.is_some() {
            "configured"
        } else {
            "missing"
        };
        AppInfo {
            version: self.version.clone(),
            platform: std::env::consts::OS.to_string(),
            profile: profile.to_string(),
            cli: self.cli.clone(),
            operations: ops,
        }
    }

    pub fn auth_state(&self) -> AuthState {
        let st = self.state.lock().unwrap();
        AuthState {
            password_set: st.password.is_some(),
        }
    }

    pub fn set_password(&self, password: String) {
        let mut st = self.state.lock().unwrap();
        st.password = Some(password);
    }

    pub fn clear_password(&self) {
        let mut st = self.state.lock().unwrap();
        st.password = None;
    }

    pub async fn select_directory(&self) -> Result<Option<FolderDto>, BridgeError> {
        let Some(picked) = (self.picker)().await else {
            return Ok(None);
        };
        let real = assert_bound_folder(&picked)?;
        let real_str = real.to_string_lossy().into_owned();
        let name = real
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or(&real_str)
            .to_string();
        let mut st = self.state.lock().unwrap();
        let rec = st.store.add_folder(real_str, name);
        Ok(Some(FolderDto {
            id: rec.id,
            name: rec.name,
        }))
    }

    pub fn list_folders(&self) -> Vec<FolderDto> {
        let st = self.state.lock().unwrap();
        st.store
            .folders()
            .into_iter()
            .map(|f| FolderDto {
                id: f.id,
                name: f.name,
            })
            .collect()
    }

    pub fn forget_folder(&self, folder_id: &str) -> bool {
        let mut st = self.state.lock().unwrap();
        st.store.remove_folder(folder_id)
    }

    fn config_for(&self, folder: &FolderRecord) -> Result<String, BridgeError> {
        let dir = self.session_dir.join("folders");
        let _ = fs::create_dir_all(&dir);
        let _ = fs::set_permissions(&dir, fs::Permissions::from_mode(0o700));
        let file = dir.join(format!("{}.toml", folder.id));
        let bound = assert_bound_folder(&folder.path)?;
        let body = format!(
            "[workspace]\nroot = {}\n\n[session]\ndir = {}\n\n[owner]\napi_base = {}\n",
            serde_json::to_string(&bound.to_string_lossy()).unwrap(),
            serde_json::to_string(&self.session_dir.to_string_lossy()).unwrap(),
            serde_json::to_string(&self.owner_api_base).unwrap()
        );
        fs::write(&file, body).map_err(|e| {
            BridgeError::protocol("config_write_failed", format!("failed to write folder config: {e}"))
        })?;
        let _ = fs::set_permissions(&file, fs::Permissions::from_mode(0o600));
        Ok(file.to_string_lossy().into_owned())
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

    fn existing_file(path: &Option<String>) -> Option<String> {
        path.as_ref().and_then(|p| {
            let meta = fs::metadata(p).ok()?;
            if meta.is_file() {
                Some(p.clone())
            } else {
                None
            }
        })
    }

    pub async fn run_op(
        &self,
        op: &str,
        params: &Map<String, Value>,
        folder_id: Option<&str>,
        stream_id: Option<&str>,
    ) -> Result<InvokeResult, BridgeError> {
        let contract = get_contract();
        let spec = contract.operations.get(op).ok_or_else(|| {
            BridgeError::invalid_request("unknown_operation", "operation is not allowlisted")
        })?;
        let staging_id = params.get("stagingId").and_then(Value::as_str);

        let (folder_opt, password_opt, apply_key) = {
            let mut st = self.state.lock().unwrap();
            let folder = match folder_id {
                Some(fid) => {
                    let f = st.store.folder(fid).ok_or_else(|| {
                        BridgeError::forbidden("unknown_folder", "folder is not bound to this shell")
                    })?;
                    Some(f)
                }
                None => None,
            };
            if let (Some(f), Some(req_grant)) = (&folder, &spec.grant) {
                if !Self::has_grant_locked(&st, req_grant, &f.id, staging_id) {
                    return Err(BridgeError::forbidden(
                        "grant_missing",
                        format!("no {req_grant} grant for this folder; run the preceding preview/diff step first"),
                    ));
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
            (folder, st.password.clone(), apply_key)
        };

        let result = async {
            let config = match &folder_opt {
                Some(f) => self.config_for(f)?,
                None => self.session_dir.join("desktop.toml").to_string_lossy().into_owned(),
            };
            let ctx = BuildContext {
                config,
                key_file: Self::existing_file(&self.key_file),
                known_hosts: Self::existing_file(&self.known_hosts),
            };
            let built = build_command(contract, op, params, &ctx)?;
            let mut env = HashMap::new();
            if let Some(pw) = password_opt {
                env.insert("HARNESS_OWNER_PASSWORD".to_string(), pw);
            }
            if folder_id.is_some() && spec.reset_cursor {
                if let Some(tid) = params.get("taskId").and_then(Value::as_str) {
                    clear_task_cursor(&self.session_dir, tid);
                }
            }
            let cwd = match &folder_opt {
                Some(f) => assert_bound_folder(&f.path)?,
                None => self.session_dir.clone(),
            };

            let emit_clone = self.emit.clone();
            let sid_owned = stream_id.map(str::to_string);
            let op_owned = op.to_string();

            let on_frame = sid_owned.as_ref().map(|sid| {
                let emit = emit_clone.clone();
                let sid = sid.clone();
                let op_name = op_owned.clone();
                move |frame: Value| {
                    if let Some(cb) = &emit {
                        cb(BridgeEvent::Frame {
                            stream_id: sid.clone(),
                            op: op_name.clone(),
                            frame,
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
                            stderr_tail: None,
                        });
                    }
                }
            });

            let res = invoke_cli(
                &self.cli,
                op,
                &built,
                declared_timeout(contract, op, 120_000),
                &cwd,
                &env,
                on_frame,
                on_state,
            )
            .await;

            if let Some(f) = &folder_opt {
                let mut st = self.state.lock().unwrap();
                if spec.grant.as_deref() == Some("preview") {
                    st.grants
                        .remove(&Self::grant_key("preview", &f.id, staging_id));
                }
                if res.ok {
                    if let Some(issued) = &spec.issues_grant {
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
            Ok(res)
        }
        .await;

        if let Some(k) = apply_key {
            let mut st = self.state.lock().unwrap();
            st.applying.remove(&k);
        }

        result
    }

    fn emit_progress(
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

    async fn step(
        &self,
        flow_id: &str,
        flow: FlowName,
        op: &str,
        params: &Map<String, Value>,
        folder_id: &str,
    ) -> Result<InvokeResult, BridgeError> {
        self.emit_progress(flow_id, flow, op, FlowStepState::Running, None, None);
        let result = self.run_op(op, params, Some(folder_id), None).await?;
        self.emit_progress(
            flow_id,
            flow,
            op,
            if result.ok {
                FlowStepState::Done
            } else {
                FlowStepState::Failed
            },
            result.frames.first().cloned(),
            result.error.clone(),
        );
        Ok(result)
    }

    async fn execute_flow(self: Arc<Self>, flow_id: String, req: RpcRequest) {
        let (flow, folder_id) = match &req {
            RpcRequest::FlowUpload { folder_id } => (FlowName::Upload, folder_id.clone()),
            RpcRequest::FlowDownload { folder_id, .. } => (FlowName::Download, folder_id.clone()),
            RpcRequest::FlowRun { folder_id, .. } => (FlowName::Run, folder_id.clone()),
            _ => return,
        };

        let exists = {
            let st = self.state.lock().unwrap();
            st.store.folder(&folder_id).is_some()
        };
        if !exists {
            self.emit_progress(
                &flow_id,
                flow,
                "complete",
                FlowStepState::Failed,
                None,
                Some(BridgeError::forbidden(
                    "unknown_folder",
                    "folder is not bound to this shell",
                )),
            );
            return;
        }

        let res: Result<(), BridgeError> = async {
            match req {
                RpcRequest::FlowUpload { .. } => {
                    let preview = self
                        .step(&flow_id, flow, "sync.preview", &Map::new(), &folder_id)
                        .await?;
                    if !preview.ok {
                        return Err(preview.error.unwrap_or_else(|| {
                            BridgeError::protocol("flow_failed", "flow did not complete")
                        }));
                    }
                    let has_preview = {
                        let st = self.state.lock().unwrap();
                        Self::has_grant_locked(&st, "preview", &folder_id, None)
                    };
                    if !has_preview {
                        return Err(BridgeError::forbidden(
                            "grant_missing",
                            "preview did not issue a grant",
                        ));
                    }
                    let next = self
                        .step(&flow_id, flow, "sync.upload", &Map::new(), &folder_id)
                        .await?;
                    {
                        let mut st = self.state.lock().unwrap();
                        st.grants
                            .remove(&Self::grant_key("preview", &folder_id, None));
                    }
                    if !next.ok {
                        return Err(next.error.unwrap_or_else(|| {
                            BridgeError::protocol("flow_failed", "flow did not complete")
                        }));
                    }
                    self.emit_progress(&flow_id, flow, "complete", FlowStepState::Done, None, None);
                }
                RpcRequest::FlowRun {
                    prompt, command_id, ..
                } => {
                    let preview = self
                        .step(&flow_id, flow, "sync.preview", &Map::new(), &folder_id)
                        .await?;
                    if !preview.ok {
                        return Err(preview.error.unwrap_or_else(|| {
                            BridgeError::protocol("flow_failed", "flow did not complete")
                        }));
                    }
                    let has_preview = {
                        let st = self.state.lock().unwrap();
                        Self::has_grant_locked(&st, "preview", &folder_id, None)
                    };
                    if !has_preview {
                        return Err(BridgeError::forbidden(
                            "grant_missing",
                            "preview did not issue a grant",
                        ));
                    }
                    let mut params = Map::new();
                    params.insert("commandId".to_string(), Value::String(command_id));
                    params.insert("prompt".to_string(), Value::String(prompt));
                    let next = self
                        .step(&flow_id, flow, "task.run", &params, &folder_id)
                        .await?;
                    {
                        let mut st = self.state.lock().unwrap();
                        st.grants
                            .remove(&Self::grant_key("preview", &folder_id, None));
                    }
                    if !next.ok {
                        return Err(next.error.unwrap_or_else(|| {
                            BridgeError::protocol("flow_failed", "flow did not complete")
                        }));
                    }
                    self.emit_progress(&flow_id, flow, "complete", FlowStepState::Done, None, None);
                }
                RpcRequest::FlowDownload {
                    staging_id, run_id, ..
                } => {
                    let mut dl_params = Map::new();
                    dl_params.insert("stagingId".to_string(), Value::String(staging_id.clone()));
                    dl_params.insert("runId".to_string(), Value::String(run_id));
                    let download = self
                        .step(&flow_id, flow, "sync.download", &dl_params, &folder_id)
                        .await?;
                    if !download.ok {
                        return Err(download.error.unwrap_or_else(|| {
                            BridgeError::protocol("flow_failed", "flow did not complete")
                        }));
                    }
                    let mut diff_params = Map::new();
                    diff_params.insert("stagingId".to_string(), Value::String(staging_id));
                    let diff = self
                        .step(&flow_id, flow, "sync.diff", &diff_params, &folder_id)
                        .await?;
                    if !diff.ok {
                        return Err(diff.error.unwrap_or_else(|| {
                            BridgeError::protocol("flow_failed", "flow did not complete")
                        }));
                    }
                    self.emit_progress(&flow_id, flow, "complete", FlowStepState::Done, None, None);
                }
                _ => {}
            }
            Ok(())
        }
        .await;

        if let Err(err) = res {
            self.emit_progress(&flow_id, flow, "complete", FlowStepState::Failed, None, Some(err));
        }
    }

    pub async fn handle(self: &Arc<Self>, req: RpcRequest) -> Result<Value, BridgeError> {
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
            RpcRequest::AuthSet { password } => {
                self.set_password(password);
                Ok(serde_json::to_value(self.auth_state()).unwrap())
            }
            RpcRequest::AuthClear => {
                self.clear_password();
                Ok(serde_json::to_value(self.auth_state()).unwrap())
            }
            RpcRequest::AuthState => Ok(serde_json::to_value(self.auth_state()).unwrap()),
            RpcRequest::Invoke {
                op,
                params,
                folder_id,
            } => {
                let res = self.run_op(&op, &params, folder_id.as_deref(), None).await?;
                Ok(serde_json::to_value(res).unwrap())
            }
            RpcRequest::StreamStart {
                op,
                params,
                folder_id,
            } => {
                let stream_id = Uuid::new_v4().to_string();
                {
                    let mut st = self.state.lock().unwrap();
                    st.streams.insert(stream_id.clone(), op.clone());
                }
                let bridge = Arc::clone(self);
                let sid = stream_id.clone();
                tokio::spawn(async move {
                    let res = bridge
                        .run_op(&op, &params, folder_id.as_deref(), Some(&sid))
                        .await;
                    match res {
                        Ok(result) => {
                            bridge.emit_event(BridgeEvent::State {
                                stream_id: sid.clone(),
                                op,
                                state: if result.ok {
                                    StreamState::Ended
                                } else {
                                    StreamState::Failed
                                },
                                attempt: 1,
                                exit_code: result.exit_code,
                                error: result.error,
                                stderr_tail: Some(result.stderr_tail),
                            });
                        }
                        Err(err) => {
                            bridge.emit_event(BridgeEvent::State {
                                stream_id: sid.clone(),
                                op,
                                state: StreamState::Failed,
                                attempt: 1,
                                exit_code: err.exit_code,
                                error: Some(err),
                                stderr_tail: None,
                            });
                        }
                    }
                    let mut st = bridge.state.lock().unwrap();
                    st.streams.remove(&sid);
                });
                Ok(json!({ "streamId": stream_id }))
            }
            RpcRequest::StreamStop { stream_id } => {
                let st = self.state.lock().unwrap();
                Ok(Value::Bool(st.streams.contains_key(&stream_id)))
            }
            flow_req @ (RpcRequest::FlowUpload { .. }
            | RpcRequest::FlowDownload { .. }
            | RpcRequest::FlowRun { .. }) => {
                let flow_id = Uuid::new_v4().to_string();
                let bridge = Arc::clone(self);
                let fid = flow_id.clone();
                tokio::spawn(async move {
                    bridge.execute_flow(fid, flow_req).await;
                });
                Ok(json!({ "flowId": flow_id }))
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
            Err(err) => json!({ "ok": false, "error": err }),
        }
    }
}

#[cfg(test)]
mod tests {
    use std::path::Path;

    use super::*;

    fn test_bridge(tmp: &Path) -> Arc<LocalFolderBridge> {
        LocalFolderBridge::new(BridgeOptions {
            cli: "/bin/false".into(),
            session_dir: tmp.join("sessions"),
            owner_api_base: "https://drakuru.com".into(),
            store_file: tmp.join("shell.json"),
            key_file: None,
            known_hosts: None,
            version: "0.1.0".into(),
            picker: Arc::new(|| Box::pin(async { None })),
            emit: None,
        })
    }

    #[tokio::test]
    async fn rpc_app_info_and_auth_and_rejects_unknown_fields() {
        let tmp = std::env::temp_dir().join(format!("harness-bridge-{}", Uuid::new_v4()));
        let bridge = test_bridge(&tmp);

        let info = bridge.rpc(json!({ "type": "app.info" })).await;
        assert_eq!(info["ok"], true);
        assert_eq!(info["data"]["profile"], "missing");

        let bad = bridge.rpc(json!({ "type": "app.info", "extra": 1 })).await;
        assert_eq!(bad["ok"], false);
        assert_eq!(bad["error"]["category"], "invalid_request");

        let auth1 = bridge.rpc(json!({ "type": "auth.set", "password": "secret" })).await;
        assert_eq!(auth1["ok"], true);
        assert_eq!(auth1["data"]["passwordSet"], true);

        let auth2 = bridge.rpc(json!({ "type": "auth.clear" })).await;
        assert_eq!(auth2["ok"], true);
        assert_eq!(auth2["data"]["passwordSet"], false);

        let _ = fs::remove_dir_all(&tmp);
    }
}
