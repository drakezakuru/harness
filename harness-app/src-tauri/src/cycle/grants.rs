use std::collections::HashMap;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{json, Map, Value};
use uuid::Uuid;

use crate::contract::get_contract;
use crate::ipc::BridgeError;

use super::CycleFolder;

const MAX_GRANTS: usize = 128;
pub(super) const PROJECT_TTL_MS: u64 = 7 * 24 * 60 * 60 * 1000;

pub(super) fn epoch_ms() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis() as u64
}

#[derive(PartialEq, Eq)]
struct Draft {
    goal: String,
    permission: String,
    preset: String,
    role: String,
    plan: bool,
}

impl Draft {
    fn from_params(p: &Map<String, Value>) -> Self {
        Self {
            goal: p.get("goal").and_then(Value::as_str).unwrap_or_default().into(),
            permission: p.get("permission").and_then(Value::as_str).unwrap_or_default().into(),
            preset: p.get("presetCycle").and_then(Value::as_str).unwrap_or("custom").into(),
            role: p.get("role").and_then(Value::as_str).unwrap_or("lead").into(),
            plan: p.get("planBeforeEdit").and_then(Value::as_bool).unwrap_or(false),
        }
    }
}

struct Grant { deadline: Instant, draft: Draft }

#[derive(Default)]
pub(super) struct Grants(HashMap<(String, String), Grant>);

impl Grants {
    pub(super) fn issue(&mut self, folder: &CycleFolder, params: &Map<String, Value>) -> Result<Value, BridgeError> {
        let now = Instant::now();
        self.0.retain(|_, grant| grant.deadline > now);
        let key = (folder.id.clone(), folder.token.clone());
        if self.0.len() >= MAX_GRANTS && !self.0.contains_key(&key) {
            return Err(BridgeError::conflict("grant_capacity", "too many outstanding cycle grants"));
        }
        let ttl = get_contract().grants["cycle"].ttl_ms;
        self.0.insert(key, Grant { deadline: now + Duration::from_millis(ttl), draft: Draft::from_params(params) });
        Ok(json!({"type":"cycle.grant", "grantId":Uuid::new_v4().to_string(), "folderToken":folder.token, "expiresAt":epoch_ms() + ttl}))
    }

    pub(super) fn consume(&mut self, folder: &CycleFolder, params: &Map<String, Value>) -> Result<(), BridgeError> {
        let key = (folder.id.clone(), folder.token.clone());
        let grant = self.0.get(&key).ok_or_else(|| BridgeError::forbidden("grant_missing", "no cycle grant for this folder; open the start card first"))?;
        if grant.deadline <= Instant::now() {
            self.0.remove(&key);
            return Err(BridgeError::forbidden("grant_expired", "cycle grant has expired"));
        }
        if grant.draft != Draft::from_params(params) {
            return Err(BridgeError::forbidden("grant_stale", "cycle draft changed since launch grant was issued"));
        }
        self.0.remove(&key);
        Ok(())
    }
}
