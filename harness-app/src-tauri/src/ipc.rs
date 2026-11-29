use std::collections::HashSet;

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::contract::{is_name, is_uuid, Contract};

pub const EVENT_CHANNEL: &str = "harness:event";
const MAX_PASSWORD: usize = 1024;
const MAX_PROMPT: usize = 20_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorCategory {
    Usage,
    Partial,
    Conflict,
    Unavailable,
    Auth,
    Unknown,
    Interrupted,
    InvalidRequest,
    Forbidden,
    SpawnFailed,
    Timeout,
    OutputLimit,
    Protocol,
    Crashed,
    CancelledLocal,
}

pub fn category_of_exit(code: i32) -> ErrorCategory {
    match code {
        1 => ErrorCategory::Partial,
        2 => ErrorCategory::Usage,
        3 => ErrorCategory::Conflict,
        4 => ErrorCategory::Unavailable,
        5 => ErrorCategory::Auth,
        6 => ErrorCategory::Unknown,
        130 => ErrorCategory::Interrupted,
        _ => ErrorCategory::Unknown,
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BridgeError {
    pub category: ErrorCategory,
    pub code: String,
    pub message: String,
    pub exit_code: Option<i32>,
}

impl BridgeError {
    pub fn new(
        category: ErrorCategory,
        code: impl Into<String>,
        message: impl Into<String>,
        exit_code: Option<i32>,
    ) -> Self {
        Self {
            category,
            code: code.into(),
            message: message.into(),
            exit_code,
        }
    }

    pub fn invalid_request(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self::new(ErrorCategory::InvalidRequest, code, message, None)
    }

    pub fn forbidden(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self::new(ErrorCategory::Forbidden, code, message, None)
    }

    pub fn conflict(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self::new(ErrorCategory::Conflict, code, message, None)
    }

    pub fn protocol(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self::new(ErrorCategory::Protocol, code, message, None)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FolderDto {
    pub id: String,
    pub name: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct InvokeResult {
    pub ok: bool,
    pub op: String,
    pub exit_code: Option<i32>,
    pub frames: Vec<Value>,
    pub text: String,
    pub stderr_tail: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<BridgeError>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StreamState {
    Running,
    Reconnecting,
    Ended,
    Detached,
    Failed,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FlowName {
    Upload,
    Download,
    Run,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FlowStepState {
    Running,
    Done,
    Failed,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum BridgeEvent {
    #[serde(rename_all = "camelCase")]
    Frame {
        stream_id: String,
        op: String,
        frame: Value,
    },
    #[serde(rename_all = "camelCase")]
    State {
        stream_id: String,
        op: String,
        state: StreamState,
        attempt: u32,
        #[serde(skip_serializing_if = "Option::is_none")]
        exit_code: Option<i32>,
        #[serde(skip_serializing_if = "Option::is_none")]
        error: Option<BridgeError>,
        #[serde(skip_serializing_if = "Option::is_none")]
        stderr_tail: Option<String>,
    },
    #[serde(rename_all = "camelCase")]
    Protocol {
        stream_id: String,
        op: String,
        message: String,
    },
    #[serde(rename_all = "camelCase")]
    Progress {
        flow_id: String,
        flow: FlowName,
        step: String,
        state: FlowStepState,
        #[serde(skip_serializing_if = "Option::is_none")]
        frame: Option<Value>,
        #[serde(skip_serializing_if = "Option::is_none")]
        error: Option<BridgeError>,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AppInfo {
    pub version: String,
    pub platform: String,
    pub profile: String,
    pub cli: String,
    pub operations: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AuthState {
    pub password_set: bool,
}

#[derive(Debug, Clone)]
pub enum RpcRequest {
    AppInfo,
    FolderChoose,
    FolderList,
    FolderForget { folder_id: String },
    AuthSet { password: String },
    AuthClear,
    AuthState,
    Invoke { op: String, params: Map<String, Value>, folder_id: Option<String> },
    StreamStart { op: String, params: Map<String, Value>, folder_id: Option<String> },
    StreamStop { stream_id: String },
    FlowUpload { folder_id: String },
    FlowDownload { folder_id: String, staging_id: String, run_id: String },
    FlowRun { folder_id: String, prompt: String, command_id: String },
}

fn only_fields(obj: &Map<String, Value>, allowed: &[&str]) -> Result<(), BridgeError> {
    let allowed_set: HashSet<&str> = allowed.iter().copied().collect();
    for k in obj.keys() {
        if k != "type" && !allowed_set.contains(k.as_str()) {
            return Err(BridgeError::invalid_request(
                "invalid_request",
                format!("unexpected field {k}"),
            ));
        }
    }
    Ok(())
}

fn require_uuid_field(obj: &Map<String, Value>, key: &str, label: &str) -> Result<String, BridgeError> {
    match obj.get(key).and_then(Value::as_str) {
        Some(v) if is_uuid(v) => Ok(v.to_string()),
        _ => Err(BridgeError::invalid_request(
            "invalid_request",
            format!("{label}: uuid expected"),
        )),
    }
}

pub fn parse_request(raw: &Value, contract: &Contract) -> Result<RpcRequest, BridgeError> {
    let obj = raw.as_object().ok_or_else(|| {
        BridgeError::invalid_request("invalid_request", "request must be an object with a type")
    })?;
    let req_type = obj.get("type").and_then(Value::as_str).ok_or_else(|| {
        BridgeError::invalid_request("invalid_request", "request must be an object with a type")
    })?;

    match req_type {
        "app.info" => {
            only_fields(obj, &[])?;
            Ok(RpcRequest::AppInfo)
        }
        "folder.choose" => {
            only_fields(obj, &[])?;
            Ok(RpcRequest::FolderChoose)
        }
        "folder.list" => {
            only_fields(obj, &[])?;
            Ok(RpcRequest::FolderList)
        }
        "auth.clear" => {
            only_fields(obj, &[])?;
            Ok(RpcRequest::AuthClear)
        }
        "auth.state" => {
            only_fields(obj, &[])?;
            Ok(RpcRequest::AuthState)
        }
        "folder.forget" => {
            only_fields(obj, &["folderId"])?;
            Ok(RpcRequest::FolderForget {
                folder_id: require_uuid_field(obj, "folderId", "folderId")?,
            })
        }
        "auth.set" => {
            only_fields(obj, &["password"])?;
            let pw = obj.get("password").and_then(Value::as_str).ok_or_else(|| {
                BridgeError::invalid_request("invalid_request", "password: non-empty string expected")
            })?;
            if pw.is_empty() || pw.len() > MAX_PASSWORD || pw.contains('\0') {
                return Err(BridgeError::invalid_request(
                    "invalid_request",
                    "password: non-empty string expected",
                ));
            }
            Ok(RpcRequest::AuthSet {
                password: pw.to_string(),
            })
        }
        "stream.stop" => {
            only_fields(obj, &["streamId"])?;
            Ok(RpcRequest::StreamStop {
                stream_id: require_uuid_field(obj, "streamId", "streamId")?,
            })
        }
        "flow.start" => {
            only_fields(obj, &["flow", "folderId", "stagingId", "runId", "prompt", "commandId"])?;
            let flow = obj.get("flow").and_then(Value::as_str).ok_or_else(|| {
                BridgeError::invalid_request("invalid_request", "unknown flow")
            })?;
            let fid = require_uuid_field(obj, "folderId", "folderId")?;
            let absent = |names: &[&str]| -> Result<(), BridgeError> {
                for n in names {
                    if obj.get(*n).is_some() {
                        return Err(BridgeError::invalid_request(
                            "invalid_request",
                            format!("flow {flow}: unexpected field {n}"),
                        ));
                    }
                }
                Ok(())
            };
            match flow {
                "upload" => {
                    absent(&["stagingId", "runId", "prompt", "commandId"])?;
                    Ok(RpcRequest::FlowUpload { folder_id: fid })
                }
                "download" => {
                    absent(&["prompt", "commandId"])?;
                    let staging_id = obj.get("stagingId").and_then(Value::as_str).filter(|s| is_name(s)).ok_or_else(|| {
                        BridgeError::invalid_request("invalid_request", "stagingId: identifier expected")
                    })?;
                    let run_id = require_uuid_field(obj, "runId", "runId")?;
                    Ok(RpcRequest::FlowDownload {
                        folder_id: fid,
                        staging_id: staging_id.to_string(),
                        run_id,
                    })
                }
                "run" => {
                    absent(&["stagingId", "runId"])?;
                    let prompt = obj.get("prompt").and_then(Value::as_str).ok_or_else(|| {
                        BridgeError::invalid_request(
                            "invalid_request",
                            "prompt: non-empty text up to 20000 characters expected",
                        )
                    })?;
                    if prompt.trim().is_empty() || prompt.len() > MAX_PROMPT || prompt.contains('\0') {
                        return Err(BridgeError::invalid_request(
                            "invalid_request",
                            "prompt: non-empty text up to 20000 characters expected",
                        ));
                    }
                    let command_id = require_uuid_field(obj, "commandId", "commandId")?;
                    Ok(RpcRequest::FlowRun {
                        folder_id: fid,
                        prompt: prompt.to_string(),
                        command_id,
                    })
                }
                _ => Err(BridgeError::invalid_request("invalid_request", "unknown flow")),
            }
        }
        "invoke" | "stream.start" => {
            only_fields(obj, &["op", "params", "folderId"])?;
            let op = obj.get("op").and_then(Value::as_str).ok_or_else(|| {
                BridgeError::invalid_request("unknown_operation", "operation is not allowlisted")
            })?;
            let spec = contract.operations.get(op).ok_or_else(|| {
                BridgeError::invalid_request("unknown_operation", "operation is not allowlisted")
            })?;
            let params = match obj.get("params") {
                None => Map::new(),
                Some(v) => v.as_object().cloned().ok_or_else(|| {
                    BridgeError::invalid_request("invalid_request", "params must be a plain object")
                })?,
            };
            let wants_stream = req_type == "stream.start";
            if wants_stream != (spec.kind == "stream") {
                return Err(BridgeError::invalid_request(
                    "invalid_request",
                    if wants_stream {
                        "operation is not a stream"
                    } else {
                        "operation is a stream: use stream.start"
                    },
                ));
            }
            let folder_id = if obj.contains_key("folderId") {
                Some(require_uuid_field(obj, "folderId", "folderId")?)
            } else {
                None
            };
            if wants_stream {
                Ok(RpcRequest::StreamStart {
                    op: op.to_string(),
                    params,
                    folder_id,
                })
            } else {
                Ok(RpcRequest::Invoke {
                    op: op.to_string(),
                    params,
                    folder_id,
                })
            }
        }
        _ => Err(BridgeError::invalid_request("invalid_request", "unknown request type")),
    }
}
