use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

use regex::Regex;
use serde::Deserialize;
use serde_json::{Map, Value};
use unicode_casefold::UnicodeCaseFold;
use unicode_normalization::UnicodeNormalization;

use crate::ipc::{BridgeError, ErrorCategory};
use crate::secret_paths_generated::{
    SECRET_COMPONENTS, SECRET_EXACT_NAMES, SECRET_PREFIXES, SECRET_SUFFIXES,
    VCS_AND_CONFIG_COMPONENTS, VCS_AND_CONFIG_EXACT,
};

const CONTRACT_JSON: &str = include_str!("../../src/shared/bridge-contract.json");
const RULES_JSON: &str = include_str!("../../src/shared/contract-rules.json");

#[derive(Debug, Clone, Deserialize)]
#[serde(untagged)]
pub enum ParamRule {
    Named(String),
    Enum(Vec<String>),
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OperationSpec {
    #[serde(default)]
    pub argv: Vec<String>,
    #[serde(default)]
    pub transport: Option<String>,
    pub kind: String,
    #[serde(default = "default_folder_policy")]
    pub folder: String,
    #[serde(default)]
    pub mutation: bool,
    #[serde(default)]
    pub confirmation: Option<String>,
    #[serde(default)]
    pub permission: bool,
    #[serde(default)]
    pub params: Vec<String>,
    #[serde(default)]
    pub optional_params: Vec<String>,
    #[serde(default)]
    pub stdin: Option<String>,
    #[serde(default)]
    pub grant: Option<String>,
    #[serde(default)]
    pub issues_grant: Option<String>,
    #[serde(default)]
    pub reset_cursor: bool,
    #[serde(default)]
    pub workspace: bool,
    #[serde(default)]
    pub ssh: bool,
    #[serde(default)]
    pub ssh_optional: bool,
    #[serde(default)]
    pub emits: Vec<String>,
    #[serde(default)]
    pub timeout_ms: Option<u64>,
}

fn default_folder_policy() -> String {
    "required".to_string()
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct GrantSpec {
    pub ttl_ms: u64,
    pub scope: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Contract {
    pub version: u32,
    pub params: HashMap<String, ParamRule>,
    pub operations: HashMap<String, OperationSpec>,
    pub exit_codes: HashMap<String, String>,
    pub grants: HashMap<String, GrantSpec>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ContractRules {
    pub version: u32,
    pub forbidden_cycle_start_fields: Vec<String>,
    pub vcs_and_config_components: Vec<String>,
    pub vcs_and_config_exact: Vec<String>,
    pub enums: HashMap<String, Vec<String>>,
}

static CONTRACT: OnceLock<Contract> = OnceLock::new();
static RULES: OnceLock<ContractRules> = OnceLock::new();
static UUID_RE: OnceLock<Regex> = OnceLock::new();
static REV_RE: OnceLock<Regex> = OnceLock::new();
static NAME_RE: OnceLock<Regex> = OnceLock::new();
static AGENT_RE: OnceLock<Regex> = OnceLock::new();
static CYCLE_ID_RE: OnceLock<Regex> = OnceLock::new();
static PLACEHOLDER_RE: OnceLock<Regex> = OnceLock::new();

pub fn get_contract() -> &'static Contract {
    CONTRACT.get_or_init(|| {
        let c: Contract = serde_json::from_str(CONTRACT_JSON).expect("valid embedded bridge-contract.json");
        assert_eq!(c.version, 2, "bridge-contract.json must be version 2");
        c
    })
}

pub fn get_rules() -> &'static ContractRules {
    RULES.get_or_init(|| {
        serde_json::from_str(RULES_JSON).expect("valid embedded contract-rules.json")
    })
}

pub fn is_uuid(s: &str) -> bool {
    let re = UUID_RE.get_or_init(|| {
        Regex::new(r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$").unwrap()
    });
    re.is_match(s)
}

pub fn is_revision(s: &str) -> bool {
    let re = REV_RE.get_or_init(|| Regex::new(r"^(?:[0-9]{1,18}|[A-Za-z0-9._:-]{1,64})$").unwrap());
    s.len() <= 64 && re.is_match(s)
}

pub fn is_name(s: &str) -> bool {
    let re = NAME_RE.get_or_init(|| Regex::new(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$").unwrap());
    s.len() <= 128 && re.is_match(s)
}

pub fn is_cycle_id(s: &str) -> bool {
    let re = CYCLE_ID_RE.get_or_init(|| Regex::new(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$").unwrap());
    s.len() <= 128 && re.is_match(s)
}

pub fn is_agent(s: &str) -> bool {
    let re = AGENT_RE.get_or_init(|| {
        Regex::new(r"^(?:root(?:\.[0-9]+)*|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$").unwrap()
    });
    re.is_match(s)
}

pub fn is_secret_path(raw_path: &str) -> bool {
    if raw_path.is_empty() || raw_path.chars().any(|c| (c as u32) < 0x20) {
        return true;
    }
    let normalized: String = raw_path.nfkc().collect();
    let after_drive = if normalized.as_bytes().first().is_some_and(u8::is_ascii_alphabetic)
        && normalized.as_bytes().get(1) == Some(&b':')
    {
        &normalized[2..]
    } else {
        &normalized
    };
    if after_drive.contains(':') {
        return true;
    }
    let parts: Vec<String> = normalized
        .replace('\\', "/")
        .split('/')
        .map(normalized_component)
        .filter(|p| !p.is_empty())
        .collect();
    for (idx, part) in parts.iter().enumerate() {
        let s = part.as_str();
        if SECRET_COMPONENTS.contains(&s)
            || SECRET_PREFIXES.iter().any(|p| s.starts_with(p))
            || SECRET_SUFFIXES.iter().any(|suf| s.ends_with(suf))
            || (idx + 1 == parts.len() && SECRET_EXACT_NAMES.contains(&s))
        {
            return true;
        }
    }
    false
}

fn normalized_component(component: &str) -> String {
    let folded: String = component.case_fold().collect();
    folded.trim_end_matches(&['.', ' '][..]).to_string()
}

pub fn is_vcs_or_config_path(raw_path: &str) -> bool {
    if raw_path.is_empty() {
        return true;
    }
    let normalized: String = raw_path.nfkc().collect();
    let parts: Vec<String> = normalized
        .replace('\\', "/")
        .split('/')
        .map(normalized_component)
        .filter(|p| !p.is_empty())
        .collect();
    for (idx, part) in parts.iter().enumerate() {
        let s = part.as_str();
        if VCS_AND_CONFIG_COMPONENTS.contains(&s)
            || (idx + 1 == parts.len() && VCS_AND_CONFIG_EXACT.contains(&s))
        {
            return true;
        }
    }
    false
}

pub fn safe_rel_path(s: &str) -> bool {
    if s.is_empty() || s.len() > 1024 || s.chars().any(|c| (c as u32) < 0x20) {
        return false;
    }
    let normalized: String = s.nfkc().collect();
    for path in [s, normalized.as_str()] {
        if path.contains('\\') || path.starts_with('/') || path.contains(':') {
            return false;
        }
        if path.split('/').any(|p| p.is_empty() || p == "." || p == "..") {
            return false;
        }
    }
    !is_secret_path(s) && !is_vcs_or_config_path(s)
}

fn text_limit(rule: &str) -> usize {
    rule.split(':')
        .nth(1)
        .and_then(|n| n.parse::<usize>().ok())
        .unwrap_or(20_000)
}

pub fn parse_permission_mode(val: Option<&Value>) -> Result<String, BridgeError> {
    let s = val.and_then(Value::as_str).unwrap_or("");
    match s {
        "read_only" | "ask" | "full" => Ok(s.to_string()),
        _ => Err(BridgeError::invalid_request(
            "unknown_permission",
            "permission must be one of read_only, ask, full",
        )),
    }
}

pub fn check_param(contract: &Contract, name: &str, val: Option<&Value>) -> Result<Vec<String>, BridgeError> {
    if name == "permission" {
        return Ok(vec![parse_permission_mode(val)?]);
    }
    let rule = contract.params.get(name).ok_or_else(|| {
        BridgeError::new(
            ErrorCategory::Protocol,
            "invalid_contract",
            format!("contract has no rule for parameter {name}"),
            None,
        )
    })?;
    let val = val.ok_or_else(|| {
        BridgeError::invalid_request("invalid_param", format!("{name}: value expected"))
    })?;

    match rule {
        ParamRule::Enum(allowed) => {
            let s = val.as_str().ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", format!("{name}: invalid value"))
            })?;
            if !allowed.iter().any(|a| a == s) {
                return Err(BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: must be one of {}", allowed.join(", ")),
                ));
            }
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r == "bool" => {
            let b = val.as_bool().ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", format!("{name}: boolean expected"))
            })?;
            Ok(vec![if b { "true" } else { "false" }.to_string()])
        }
        ParamRule::Named(r) if r == "revision" => {
            let s = val.as_str().filter(|s| is_revision(s)).ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", format!("{name}: invalid revision"))
            })?;
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r.starts_with("integer:") => {
            let parts: Vec<i64> = r
                .split(':')
                .skip(1)
                .filter_map(|p| p.parse::<i64>().ok())
                .collect();
            let (low, high) = (parts.first().copied().unwrap_or(0), parts.get(1).copied().unwrap_or(0));
            let n = val.as_i64().filter(|_| val.is_i64() || val.is_u64()).ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", "integer outside bounds")
            })?;
            if n < low || n > high {
                return Err(BridgeError::invalid_request("invalid_param", "integer outside bounds"));
            }
            Ok(vec![n.to_string()])
        }
        ParamRule::Named(r) if r == "execution-settings" => {
            let s = val.as_str().filter(|s| s.len() <= 65536).ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", "invalid execution settings")
            })?;
            let parsed: Value = serde_json::from_str(s).map_err(|_| {
                BridgeError::invalid_request("invalid_param", "invalid execution settings")
            })?;
            if !parsed.is_object() {
                return Err(BridgeError::invalid_request("invalid_param", "invalid execution settings"));
            }
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r == "uuid" => {
            let s = val.as_str().filter(|s| is_uuid(s)).ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", format!("{name}: uuid expected"))
            })?;
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r == "name" => {
            let s = val.as_str().filter(|s| is_name(s)).ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", format!("{name}: identifier expected"))
            })?;
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r == "cycleId" => {
            let s = val.as_str().filter(|s| is_cycle_id(s)).ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", format!("{name}: cycle id expected"))
            })?;
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r == "agent" => {
            let s = val.as_str().filter(|s| is_agent(s)).ok_or_else(|| {
                BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: root, root.N or task uuid expected"),
                )
            })?;
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r == "relpath" => {
            let s = val.as_str().filter(|s| safe_rel_path(s)).ok_or_else(|| {
                BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: safe non-secret relative path expected"),
                )
            })?;
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r == "paths" => {
            let arr = val.as_array().ok_or_else(|| {
                BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: a non-empty list of safe relative paths expected"),
                )
            })?;
            if arr.is_empty() || arr.len() > 500 {
                return Err(BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: a non-empty list of safe relative paths expected"),
                ));
            }
            let mut out = Vec::with_capacity(arr.len());
            for item in arr {
                let s = item.as_str().filter(|s| safe_rel_path(s)).ok_or_else(|| {
                    BridgeError::invalid_request(
                        "invalid_param",
                        format!("{name}: a non-empty list of safe relative paths expected"),
                    )
                })?;
                out.push(s.to_string());
            }
            Ok(out)
        }
        ParamRule::Named(r) if r == "resolutions" => {
            let obj = val.as_object().ok_or_else(|| {
                BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: plain object mapping paths to resolutions expected"),
                )
            })?;
            if obj.is_empty() || obj.len() > 500 {
                return Err(BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: 1..500 resolutions expected"),
                ));
            }
            for (rel, choice) in obj {
                if !safe_rel_path(rel) {
                    return Err(BridgeError::invalid_request(
                        "invalid_param",
                        format!("{name}: invalid or protected path {rel}"),
                    ));
                }
                match choice.as_str() {
                    Some("keep_current" | "revert_agent") => {}
                    _ => {
                        return Err(BridgeError::invalid_request(
                            "invalid_param",
                            format!("{name}: resolution for {rel} must be keep_current|revert_agent"),
                        ));
                    }
                }
            }
            Ok(vec![serde_json::to_string(obj).unwrap()])
        }
        ParamRule::Named(r) if r.starts_with("text") => {
            let max = text_limit(r);
            let s = val.as_str().ok_or_else(|| {
                BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: non-empty text up to {max} bytes expected"),
                )
            })?;
            if s.trim().is_empty() || s.len() > max || s.contains('\0') {
                return Err(BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: non-empty text up to {max} bytes expected"),
                ));
            }
            Ok(vec![s.to_string()])
        }
        _ => Err(BridgeError::new(
            ErrorCategory::Protocol,
            "invalid_contract",
            format!("{name}: unsupported rule"),
            None,
        )),
    }
}

pub fn validate_operation_params(
    contract: &Contract,
    op: &str,
    params: &Map<String, Value>,
) -> Result<HashMap<String, Vec<String>>, BridgeError> {
    let spec = contract.operations.get(op).ok_or_else(|| {
        BridgeError::invalid_request("unknown_operation", "operation is not allowlisted")
    })?;
    let rules = get_rules();
    if op == "cycle.start" || op == "cycle.grant" {
        for forbidden in &rules.forbidden_cycle_start_fields {
            if params.contains_key(forbidden) {
                return Err(BridgeError::invalid_request(
                    "unexpected_param",
                    format!("{op}: parameter {forbidden} is forbidden"),
                ));
            }
        }
    }
    let accepted: HashSet<&str> = spec
        .params
        .iter()
        .chain(spec.optional_params.iter())
        .map(String::as_str)
        .collect();
    for key in params.keys() {
        if !accepted.contains(key.as_str()) {
            return Err(BridgeError::invalid_request(
                "unexpected_param",
                format!("{op}: parameter {key} is not accepted"),
            ));
        }
    }

    let mut checked: HashMap<String, Vec<String>> = HashMap::new();
    for name in &spec.params {
        checked.insert(name.clone(), check_param(contract, name, params.get(name))?);
    }
    for name in &spec.optional_params {
        if let Some(val) = params.get(name) {
            if !val.is_null() {
                checked.insert(name.clone(), check_param(contract, name, Some(val))?);
            }
        }
    }
    Ok(checked)
}

pub struct BuildContext {
    pub config: String,
    pub key_file: Option<String>,
    pub known_hosts: Option<String>,
    pub workspace: Option<String>,
}

pub struct BuiltCommand {
    pub argv: Vec<String>,
    pub stdin: Option<String>,
}

pub fn build_command(
    contract: &Contract,
    op: &str,
    params: &Map<String, Value>,
    ctx: &BuildContext,
) -> Result<BuiltCommand, BridgeError> {
    let spec = contract.operations.get(op).ok_or_else(|| {
        BridgeError::invalid_request("unknown_operation", "operation is not allowlisted")
    })?;
    let checked = validate_operation_params(contract, op, params)?;
    if spec.argv.is_empty() {
        return Ok(BuiltCommand {
            argv: Vec::new(),
            stdin: None,
        });
    }

    let ph_re = PLACEHOLDER_RE.get_or_init(|| Regex::new(r"^\{(\w+)(\*)?\}$").unwrap());
    let mut argv: Vec<String> = Vec::new();
    for part in &spec.argv {
        let Some(caps) = ph_re.captures(part) else {
            argv.push(part.clone());
            continue;
        };
        let key = caps.get(1).unwrap().as_str();
        let is_list = caps.get(2).is_some();
        if key == "config" {
            argv.push(ctx.config.clone());
        } else if key == "workspace" {
            let ws = ctx.workspace.as_ref().ok_or_else(|| {
                BridgeError::forbidden("folder_required", format!("{op}: a bound folder is required"))
            })?;
            argv.push(ws.clone());
        } else if key == "keyFile" || key == "knownHosts" {
            let val = if key == "keyFile" {
                ctx.key_file.as_ref()
            } else {
                ctx.known_hosts.as_ref()
            };
            match val {
                None => {
                    if !spec.ssh_optional {
                        return Err(BridgeError::forbidden(
                            "ssh_not_configured",
                            format!("{op}: {key} is not configured"),
                        ));
                    }
                    argv.pop();
                }
                Some(v) => argv.push(v.clone()),
            }
        } else if spec.stdin.as_deref() == Some(key) {
            continue;
        } else {
            let values = checked.get(key).ok_or_else(|| {
                BridgeError::protocol(
                    "invalid_contract",
                    format!("{op}: placeholder {key} has no parameter"),
                )
            })?;
            if !is_list && values.len() != 1 {
                return Err(BridgeError::protocol(
                    "invalid_contract",
                    format!("{op}: {key} is not a list"),
                ));
            }
            argv.extend(values.iter().cloned());
        }
    }

    let stdin = spec
        .stdin
        .as_ref()
        .and_then(|k| checked.get(k))
        .and_then(|v| v.first().cloned());

    Ok(BuiltCommand { argv, stdin })
}
