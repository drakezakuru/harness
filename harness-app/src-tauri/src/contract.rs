use std::collections::HashMap;
use std::sync::OnceLock;

use regex::Regex;
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::ipc::{BridgeError, ErrorCategory};

const CONTRACT_JSON: &str = include_str!("../../src/shared/bridge-contract.json");

#[derive(Debug, Clone, Deserialize)]
#[serde(untagged)]
pub enum ParamRule {
    Named(String),
    Enum(Vec<String>),
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OperationSpec {
    pub argv: Vec<String>,
    pub kind: String,
    #[serde(default)]
    pub emits: Vec<String>,
    #[serde(default)]
    pub params: Vec<String>,
    pub stdin: Option<String>,
    pub workspace: bool,
    #[serde(default)]
    pub ssh: bool,
    #[serde(default)]
    pub ssh_optional: bool,
    #[serde(default)]
    pub reset_cursor: bool,
    pub grant: Option<String>,
    pub issues_grant: Option<String>,
    pub timeout_ms: Option<u64>,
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
    pub grants: HashMap<String, GrantSpec>,
}

static CONTRACT: OnceLock<Contract> = OnceLock::new();
static UUID_RE: OnceLock<Regex> = OnceLock::new();
static NAME_RE: OnceLock<Regex> = OnceLock::new();
static AGENT_RE: OnceLock<Regex> = OnceLock::new();
static PART_RE: OnceLock<Regex> = OnceLock::new();
static REV_RE: OnceLock<Regex> = OnceLock::new();
static PLACEHOLDER_RE: OnceLock<Regex> = OnceLock::new();

pub fn get_contract() -> &'static Contract {
    CONTRACT.get_or_init(|| {
        serde_json::from_str(CONTRACT_JSON).expect("valid embedded bridge-contract.json")
    })
}

pub fn is_uuid(v: &str) -> bool {
    UUID_RE
        .get_or_init(|| {
            Regex::new(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$").unwrap()
        })
        .is_match(v)
}

pub fn is_name(v: &str) -> bool {
    NAME_RE
        .get_or_init(|| Regex::new(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$").unwrap())
        .is_match(v)
}

pub fn is_agent(v: &str) -> bool {
    AGENT_RE
        .get_or_init(|| {
            Regex::new(r"^(root|root\.[0-9]{1,3}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$").unwrap()
        })
        .is_match(v)
}

pub fn safe_rel_path(v: &str) -> bool {
    if v.is_empty() || v.len() > 1024 || v.starts_with('/') || v.contains('\\') || v.contains('\0') {
        return false;
    }
    let part_re = PART_RE
        .get_or_init(|| Regex::new(r"^[A-Za-z0-9_][A-Za-z0-9_. -]{0,254}$").unwrap());
    v.split('/').all(|part| part != ".." && part_re.is_match(part))
}

fn text_limit(rule: &str) -> usize {
    rule.split(':')
        .nth(1)
        .and_then(|s| s.parse::<usize>().ok())
        .filter(|&n| n > 0)
        .unwrap_or(4000)
}

pub fn check_param(contract: &Contract, name: &str, value: Option<&Value>) -> Result<Vec<String>, BridgeError> {
    let rule = contract.params.get(name).ok_or_else(|| {
        BridgeError::invalid_request("unknown_param", format!("unknown parameter {name}"))
    })?;
    let val = value.unwrap_or(&Value::Null);

    match rule {
        ParamRule::Enum(allowed) => {
            let s = val.as_str().ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", format!("{name}: value not allowed"))
            })?;
            if !allowed.iter().any(|a| a == s) {
                return Err(BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: value not allowed"),
                ));
            }
            Ok(vec![s.to_string()])
        }
        ParamRule::Named(r) if r == "revision" => {
            let s = val.as_str().ok_or_else(|| {
                BridgeError::invalid_request("invalid_param", "invalid revision")
            })?;
            let rev_re = REV_RE.get_or_init(|| Regex::new(r"^[1-9][0-9]{0,18}$").unwrap());
            if !rev_re.is_match(s) || s.parse::<i64>().is_err() {
                return Err(BridgeError::invalid_request("invalid_param", "invalid revision"));
            }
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
        ParamRule::Named(r) if r == "agent" => {
            let s = val.as_str().filter(|s| is_agent(s)).ok_or_else(|| {
                BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: root, root.N or task uuid expected"),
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
        ParamRule::Named(r) if r.starts_with("text") => {
            let max = text_limit(r);
            let s = val.as_str().ok_or_else(|| {
                BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: non-empty text up to {max} characters expected"),
                )
            })?;
            if s.trim().is_empty() || s.len() > max || s.contains('\0') {
                return Err(BridgeError::invalid_request(
                    "invalid_param",
                    format!("{name}: non-empty text up to {max} characters expected"),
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

pub struct BuildContext {
    pub config: String,
    pub key_file: Option<String>,
    pub known_hosts: Option<String>,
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
    for key in params.keys() {
        if !spec.params.iter().any(|p| p == key) {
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn loads_embedded_contract_and_builds_doctor() {
        let c = get_contract();
        assert!(c.operations.contains_key("doctor"));
        let built = build_command(
            c,
            "doctor",
            &Map::new(),
            &BuildContext {
                config: "/tmp/desktop.toml".into(),
                key_file: None,
                known_hosts: None,
            },
        )
        .unwrap();
        assert!(built.argv.contains(&"--config".to_string()));
        assert!(built.argv.contains(&"/tmp/desktop.toml".to_string()));
    }
}
