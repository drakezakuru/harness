import { useCallback, useMemo, useState } from "react";
import { parsePermissionMode, type PermissionMode } from "../../shared/permissions";
import type { McpServerRow } from "../settings/McpSection";
import { validResources } from "./preferences";
import type { ResourceDraft } from "./types";

export const BACKENDS_STORAGE_KEY = "harness.studio.backends.v1";

export type BackendKind = "local" | "remote";

export interface BackendProfile {
  id: string;
  label: string;
  url: string;
  kind: BackendKind;
}

export type BackendFlagValue = boolean | string | number;

export interface BackendScopedSettings {
  approvalMode: PermissionMode;
  cycleEngineMode: "fake" | "real";
  resources: ResourceDraft;
  customFlags: Record<string, BackendFlagValue>;
}

export interface BackendScopedLlm {
  model: string;
  baseUrl: string;
  probeState: "idle" | "reachable" | "unreachable";
  probeStatusCode?: number;
  probeMessage?: string;
}

export interface BackendAutomationRule {
  id: string;
  name: string;
  schedule: string;
  prompt: string;
  enabled: boolean;
}

export interface BackendScopedState {
  settings: BackendScopedSettings;
  llm: BackendScopedLlm;
  mcp: McpServerRow[];
  automations: BackendAutomationRule[];
}

export interface BackendsRegistrySnapshot {
  activeBackendId: string;
  profiles: BackendProfile[];
  scopes: Record<string, BackendScopedState>;
}

export const DEFAULT_LOCAL_BACKEND: BackendProfile = {
  id: "local",
  label: "Local Sqwidix",
  url: "http://127.0.0.1:12040",
  kind: "local",
};

export const DEFAULT_BACKEND_MCP_SERVERS: McpServerRow[] = [
  { name: "docs-local", transport: "stdio", endpoint: "local-mcp-docs", trusted: false },
];

export const DEFAULT_BACKEND_RESOURCES: ResourceDraft = {
  tasksMax: 128,
  memoryMaxMib: 2048,
  cpuQuotaPercent: 100,
};

export function createDefaultBackendScopedState(): BackendScopedState {
  return {
    settings: {
      approvalMode: "ask",
      cycleEngineMode: "fake",
      resources: { ...DEFAULT_BACKEND_RESOURCES },
      customFlags: {},
    },
    llm: {
      model: "Local review",
      baseUrl: "",
      probeState: "idle",
    },
    mcp: DEFAULT_BACKEND_MCP_SERVERS.map((row) => ({ ...row })),
    automations: [],
  };
}

export type BackendUrlErrorCode =
  | "empty"
  | "invalid_url"
  | "disallowed_scheme"
  | "embedded_credentials"
  | "query_or_hash";

export type BackendUrlValidationResult =
  | { ok: true; url: string }
  | { ok: false; errorCode: BackendUrlErrorCode };

export function validateBackendUrl(raw: string): BackendUrlValidationResult {
  const trimmed = raw.trim();
  if (!trimmed) return { ok: false, errorCode: "empty" };
  if (/[\s\\]/.test(trimmed)) return { ok: false, errorCode: "invalid_url" };

  const schemeMatch = /^([a-zA-Z][a-zA-Z0-9+.-]*):/.exec(trimmed);
  if (!schemeMatch) return { ok: false, errorCode: "invalid_url" };
  const scheme = schemeMatch[1]!.toLowerCase();
  if (scheme !== "http" && scheme !== "https") {
    return { ok: false, errorCode: "disallowed_scheme" };
  }
  if (!/^https?:\/\/[^/]/i.test(trimmed)) {
    return { ok: false, errorCode: "invalid_url" };
  }

  const authority = trimmed.slice(trimmed.indexOf("://") + 3).split(/[/?#]/)[0] ?? "";
  if (authority.includes("@")) {
    return { ok: false, errorCode: "embedded_credentials" };
  }

  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return { ok: false, errorCode: "disallowed_scheme" };
    }
    if (parsed.username || parsed.password) {
      return { ok: false, errorCode: "embedded_credentials" };
    }
    if (parsed.search || parsed.hash) {
      return { ok: false, errorCode: "query_or_hash" };
    }
    if (!parsed.hostname) {
      return { ok: false, errorCode: "invalid_url" };
    }
    return { ok: true, url: parsed.href.replace(/\/+$/, "") };
  } catch {
    return { ok: false, errorCode: "invalid_url" };
  }
}

export function normalizeBackendId(raw: string): string {
  return raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 64);
}

function sanitizeCustomFlags(raw: unknown): Record<string, BackendFlagValue> {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return {};
  const result: Record<string, BackendFlagValue> = {};
  for (const [key, value] of Object.entries(raw)) {
    if (!key || typeof key !== "string") continue;
    if (typeof value === "boolean" || typeof value === "string" || (typeof value === "number" && Number.isFinite(value))) {
      result[key] = value;
    }
  }
  return result;
}

function sanitizeMcpRows(raw: unknown): McpServerRow[] {
  if (!Array.isArray(raw)) return DEFAULT_BACKEND_MCP_SERVERS.map((row) => ({ ...row }));
  const rows: McpServerRow[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const rec = item as Record<string, unknown>;
    const name = typeof rec.name === "string" ? rec.name.trim() : "";
    const transport = rec.transport === "http" ? "http" : rec.transport === "stdio" ? "stdio" : null;
    const endpoint = typeof rec.endpoint === "string" ? rec.endpoint.trim() : "";
    if (!name || !transport || !endpoint) continue;
    rows.push({
      name,
      transport,
      endpoint,
      trusted: rec.trusted === true,
    });
  }
  return rows;
}

function sanitizeAutomations(raw: unknown): BackendAutomationRule[] {
  if (!Array.isArray(raw)) return [];
  const rules: BackendAutomationRule[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    const rec = item as Record<string, unknown>;
    const id = typeof rec.id === "string" ? rec.id.trim() : "";
    const name = typeof rec.name === "string" ? rec.name.trim() : "";
    const schedule = typeof rec.schedule === "string" ? rec.schedule.trim() : "";
    const prompt = typeof rec.prompt === "string" ? rec.prompt : "";
    if (!id || !name || !schedule) continue;
    rules.push({
      id,
      name,
      schedule,
      prompt,
      enabled: rec.enabled === true,
    });
  }
  return rules;
}

function sanitizeScopedState(raw: unknown): BackendScopedState {
  const fallback = createDefaultBackendScopedState();
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return fallback;
  const rec = raw as Record<string, unknown>;

  const rawSettings =
    rec.settings && typeof rec.settings === "object" && !Array.isArray(rec.settings)
      ? (rec.settings as Record<string, unknown>)
      : {};
  const resourcesCandidate = rawSettings.resources as ResourceDraft | undefined;
  const settings: BackendScopedSettings = {
    approvalMode: parsePermissionMode(rawSettings.approvalMode),
    cycleEngineMode: rawSettings.cycleEngineMode === "real" ? "real" : "fake",
    resources: resourcesCandidate && validResources(resourcesCandidate)
      ? { ...resourcesCandidate }
      : { ...fallback.settings.resources },
    customFlags: sanitizeCustomFlags(rawSettings.customFlags),
  };

  const rawLlm =
    rec.llm && typeof rec.llm === "object" && !Array.isArray(rec.llm)
      ? (rec.llm as Record<string, unknown>)
      : {};
  const rawBaseUrl = typeof rawLlm.baseUrl === "string" ? rawLlm.baseUrl.trim() : "";
  const validatedBaseUrl = rawBaseUrl ? validateBackendUrl(rawBaseUrl) : null;
  const probeState =
    rawLlm.probeState === "reachable" || rawLlm.probeState === "unreachable" ? rawLlm.probeState : "idle";
  const llm: BackendScopedLlm = {
    model: typeof rawLlm.model === "string" && rawLlm.model.trim() ? rawLlm.model.trim() : fallback.llm.model,
    baseUrl: validatedBaseUrl?.ok ? validatedBaseUrl.url : "",
    probeState,
    ...(typeof rawLlm.probeStatusCode === "number" && Number.isInteger(rawLlm.probeStatusCode)
      ? { probeStatusCode: rawLlm.probeStatusCode }
      : {}),
    ...(typeof rawLlm.probeMessage === "string" && rawLlm.probeMessage ? { probeMessage: rawLlm.probeMessage } : {}),
  };

  return {
    settings,
    llm,
    mcp: sanitizeMcpRows(rec.mcp),
    automations: sanitizeAutomations(rec.automations),
  };
}

/** Strictly whitelists non-secret backend metadata & scoped settings, stripping any secret fields. */
export function sanitizeBackendsSnapshot(raw: unknown): BackendsRegistrySnapshot {
  const base: BackendsRegistrySnapshot = {
    activeBackendId: DEFAULT_LOCAL_BACKEND.id,
    profiles: [{ ...DEFAULT_LOCAL_BACKEND }],
    scopes: { [DEFAULT_LOCAL_BACKEND.id]: createDefaultBackendScopedState() },
  };
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return base;
  const rec = raw as Record<string, unknown>;

  const profiles: BackendProfile[] = [];
  const seen = new Set<string>();
  if (Array.isArray(rec.profiles)) {
    for (const item of rec.profiles) {
      if (!item || typeof item !== "object" || Array.isArray(item)) continue;
      const p = item as Record<string, unknown>;
      const id = typeof p.id === "string" ? normalizeBackendId(p.id) : "";
      const label = typeof p.label === "string" ? p.label.trim() : "";
      const urlCheck = typeof p.url === "string" ? validateBackendUrl(p.url) : null;
      const kind: BackendKind = p.kind === "local" ? "local" : "remote";
      if (!id || !label || !urlCheck?.ok || seen.has(id)) continue;
      seen.add(id);
      profiles.push({ id, label, url: urlCheck.url, kind });
    }
  }

  if (!seen.has(DEFAULT_LOCAL_BACKEND.id)) {
    profiles.unshift({ ...DEFAULT_LOCAL_BACKEND });
    seen.add(DEFAULT_LOCAL_BACKEND.id);
  }

  const rawScopes =
    rec.scopes && typeof rec.scopes === "object" && !Array.isArray(rec.scopes)
      ? (rec.scopes as Record<string, unknown>)
      : {};
  const scopes: Record<string, BackendScopedState> = {};
  for (const profile of profiles) {
    scopes[profile.id] = sanitizeScopedState(rawScopes[profile.id]);
  }

  const requestedActive = typeof rec.activeBackendId === "string" ? normalizeBackendId(rec.activeBackendId) : "";
  const activeBackendId = seen.has(requestedActive) ? requestedActive : DEFAULT_LOCAL_BACKEND.id;

  return { activeBackendId, profiles, scopes };
}

export function loadBackendsSnapshot(): { snapshot: BackendsRegistrySnapshot; persisted: boolean } {
  try {
    const raw = window.localStorage.getItem(BACKENDS_STORAGE_KEY);
    if (raw === null) {
      return { snapshot: sanitizeBackendsSnapshot(null), persisted: false };
    }
    const parsed: unknown = JSON.parse(raw);
    return { snapshot: sanitizeBackendsSnapshot(parsed), persisted: true };
  } catch {
    return { snapshot: sanitizeBackendsSnapshot(null), persisted: false };
  }
}

export function saveBackendsSnapshot(snapshot: BackendsRegistrySnapshot): boolean {
  try {
    const clean = sanitizeBackendsSnapshot(snapshot);
    window.localStorage.setItem(BACKENDS_STORAGE_KEY, JSON.stringify(clean));
    return true;
  } catch {
    return false;
  }
}

export type AddBackendInput = {
  id?: string;
  label: string;
  url: string;
  kind?: BackendKind;
};

export type AddBackendErrorCode =
  | BackendUrlErrorCode
  | "empty_label"
  | "invalid_id"
  | "duplicate_id";

export type AddBackendResult =
  | { ok: true; profile: BackendProfile }
  | { ok: false; errorCode: AddBackendErrorCode };

export function useBackendsRegistry() {
  const initial = useMemo(() => loadBackendsSnapshot(), []);
  const [snapshot, setSnapshot] = useState<BackendsRegistrySnapshot>(() => initial.snapshot);
  const [hasExplicitLocalCycleMode, setHasExplicitLocalCycleMode] = useState<boolean>(() => initial.persisted);
  // In-memory-only credentials keyed by backendId; never persisted to web storage or URLs.
  const [keysByBackend, setKeysByBackend] = useState<Map<string, string>>(() => new Map());

  const mutateSnapshot = useCallback((updater: (prev: BackendsRegistrySnapshot) => BackendsRegistrySnapshot) => {
    setSnapshot((prev) => {
      const next = sanitizeBackendsSnapshot(updater(prev));
      saveBackendsSnapshot(next);
      return next;
    });
  }, []);

  const activeBackend = useMemo(
    () => snapshot.profiles.find((p) => p.id === snapshot.activeBackendId) ?? snapshot.profiles[0]!,
    [snapshot.profiles, snapshot.activeBackendId],
  );

  const activeScope = useMemo(
    () => snapshot.scopes[activeBackend.id] ?? createDefaultBackendScopedState(),
    [snapshot.scopes, activeBackend.id],
  );

  const getScopedState = useCallback(
    (backendId = activeBackend.id): BackendScopedState =>
      snapshot.scopes[backendId] ?? createDefaultBackendScopedState(),
    [snapshot.scopes, activeBackend.id],
  );

  const addBackend = useCallback(
    (input: AddBackendInput, options: { select?: boolean } = {}): AddBackendResult => {
      const label = input.label.trim();
      if (!label) return { ok: false, errorCode: "empty_label" };

      const urlCheck = validateBackendUrl(input.url);
      if (!urlCheck.ok) return { ok: false, errorCode: urlCheck.errorCode };

      const derivedId = normalizeBackendId(input.id?.trim() ? input.id : label);
      if (!derivedId) return { ok: false, errorCode: "invalid_id" };
      if (snapshot.profiles.some((p) => p.id === derivedId)) {
        return { ok: false, errorCode: "duplicate_id" };
      }

      const profile: BackendProfile = {
        id: derivedId,
        label,
        url: urlCheck.url,
        kind: input.kind === "local" ? "local" : "remote",
      };

      mutateSnapshot((prev) => {
        if (prev.profiles.some((p) => p.id === profile.id)) return prev;
        return {
          activeBackendId: options.select === false ? prev.activeBackendId : profile.id,
          profiles: [...prev.profiles, profile],
          scopes: {
            ...prev.scopes,
            [profile.id]: createDefaultBackendScopedState(),
          },
        };
      });

      return { ok: true, profile };
    },
    [snapshot.profiles, mutateSnapshot],
  );

  const selectBackend = useCallback(
    (backendId: string): boolean => {
      const normalized = normalizeBackendId(backendId);
      if (!snapshot.profiles.some((p) => p.id === normalized)) return false;
      mutateSnapshot((prev) => ({ ...prev, activeBackendId: normalized }));
      return true;
    },
    [snapshot.profiles, mutateSnapshot],
  );

  const removeBackend = useCallback(
    (backendId: string): boolean => {
      const normalized = normalizeBackendId(backendId);
      if (normalized === DEFAULT_LOCAL_BACKEND.id) return false;
      if (!snapshot.profiles.some((p) => p.id === normalized)) return false;

      mutateSnapshot((prev) => {
        const nextProfiles = prev.profiles.filter((p) => p.id !== normalized);
        const { [normalized]: _removed, ...restScopes } = prev.scopes;
        return {
          activeBackendId: prev.activeBackendId === normalized ? DEFAULT_LOCAL_BACKEND.id : prev.activeBackendId,
          profiles: nextProfiles,
          scopes: restScopes,
        };
      });

      setKeysByBackend((prev) => {
        if (!prev.has(normalized)) return prev;
        const next = new Map(prev);
        next.delete(normalized);
        return next;
      });
      return true;
    },
    [snapshot.profiles, mutateSnapshot],
  );

  const getBackendKey = useCallback(
    (backendId = activeBackend.id): string => keysByBackend.get(backendId) ?? "",
    [keysByBackend, activeBackend.id],
  );

  const hasBackendKey = useCallback(
    (backendId = activeBackend.id): boolean => (keysByBackend.get(backendId) ?? "").length > 0,
    [keysByBackend, activeBackend.id],
  );

  const setBackendKey = useCallback(
    (value: string, backendId = activeBackend.id) => {
      setKeysByBackend((prev) => {
        const next = new Map(prev);
        if (value.length === 0) next.delete(backendId);
        else next.set(backendId, value);
        return next;
      });
    },
    [activeBackend.id],
  );

  const clearBackendKey = useCallback(
    (backendId = activeBackend.id) => {
      setKeysByBackend((prev) => {
        if (!prev.has(backendId)) return prev;
        const next = new Map(prev);
        next.delete(backendId);
        return next;
      });
    },
    [activeBackend.id],
  );

  const updateScopedSettings = useCallback(
    (patch: Partial<BackendScopedSettings>, backendId = activeBackend.id) => {
      if (backendId === DEFAULT_LOCAL_BACKEND.id && patch.cycleEngineMode !== undefined) {
        setHasExplicitLocalCycleMode(true);
      }
      mutateSnapshot((prev) => {
        const current = prev.scopes[backendId] ?? createDefaultBackendScopedState();
        return {
          ...prev,
          scopes: {
            ...prev.scopes,
            [backendId]: {
              ...current,
              settings: {
                ...current.settings,
                ...patch,
                resources: patch.resources ? { ...patch.resources } : current.settings.resources,
                customFlags: patch.customFlags ? { ...patch.customFlags } : current.settings.customFlags,
              },
            },
          },
        };
      });
    },
    [activeBackend.id, mutateSnapshot],
  );

  const setCustomFlag = useCallback(
    (flagName: string, value: BackendFlagValue | undefined, backendId = activeBackend.id) => {
      const name = flagName.trim();
      if (!name) return;
      mutateSnapshot((prev) => {
        const current = prev.scopes[backendId] ?? createDefaultBackendScopedState();
        const nextFlags = { ...current.settings.customFlags };
        if (value === undefined) delete nextFlags[name];
        else nextFlags[name] = value;
        return {
          ...prev,
          scopes: {
            ...prev.scopes,
            [backendId]: {
              ...current,
              settings: { ...current.settings, customFlags: nextFlags },
            },
          },
        };
      });
    },
    [activeBackend.id, mutateSnapshot],
  );

  const updateScopedLlm = useCallback(
    (patch: Partial<BackendScopedLlm>, backendId = activeBackend.id) => {
      mutateSnapshot((prev) => {
        const current = prev.scopes[backendId] ?? createDefaultBackendScopedState();
        return {
          ...prev,
          scopes: {
            ...prev.scopes,
            [backendId]: {
              ...current,
              llm: { ...current.llm, ...patch },
            },
          },
        };
      });
    },
    [activeBackend.id, mutateSnapshot],
  );

  const setScopedMcp = useCallback(
    (updater: McpServerRow[] | ((prev: McpServerRow[]) => McpServerRow[]), backendId = activeBackend.id) => {
      mutateSnapshot((prev) => {
        const current = prev.scopes[backendId] ?? createDefaultBackendScopedState();
        const nextMcp = typeof updater === "function" ? updater(current.mcp) : updater;
        return {
          ...prev,
          scopes: {
            ...prev.scopes,
            [backendId]: { ...current, mcp: nextMcp },
          },
        };
      });
    },
    [activeBackend.id, mutateSnapshot],
  );

  const toggleScopedMcpTrusted = useCallback(
    (serverName: string, backendId = activeBackend.id) => {
      setScopedMcp(
        (prev) => prev.map((row) => (row.name === serverName ? { ...row, trusted: !row.trusted } : row)),
        backendId,
      );
    },
    [setScopedMcp, activeBackend.id],
  );

  const addScopedMcpServer = useCallback(
    (server: McpServerRow, backendId = activeBackend.id) => {
      const name = server.name.trim();
      const endpoint = server.endpoint.trim();
      if (!name || !endpoint) return false;
      setScopedMcp((prev) => {
        if (prev.some((row) => row.name === name)) return prev;
        return [...prev, { ...server, name, endpoint }];
      }, backendId);
      return true;
    },
    [setScopedMcp, activeBackend.id],
  );

  const removeScopedMcpServer = useCallback(
    (serverName: string, backendId = activeBackend.id) => {
      setScopedMcp((prev) => prev.filter((row) => row.name !== serverName), backendId);
    },
    [setScopedMcp, activeBackend.id],
  );

  const setScopedAutomations = useCallback(
    (
      updater: BackendAutomationRule[] | ((prev: BackendAutomationRule[]) => BackendAutomationRule[]),
      backendId = activeBackend.id,
    ) => {
      mutateSnapshot((prev) => {
        const current = prev.scopes[backendId] ?? createDefaultBackendScopedState();
        const nextAutomations = typeof updater === "function" ? updater(current.automations) : updater;
        return {
          ...prev,
          scopes: {
            ...prev.scopes,
            [backendId]: { ...current, automations: nextAutomations },
          },
        };
      });
    },
    [activeBackend.id, mutateSnapshot],
  );

  const addScopedAutomation = useCallback(
    (rule: Omit<BackendAutomationRule, "id"> & { id?: string }, backendId = activeBackend.id): boolean => {
      const name = rule.name.trim();
      const schedule = rule.schedule.trim();
      if (!name || !schedule) return false;
      const id = rule.id?.trim() || `auto-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`;
      setScopedAutomations(
        (prev) => [...prev, { id, name, schedule, prompt: rule.prompt.trim(), enabled: rule.enabled }],
        backendId,
      );
      return true;
    },
    [setScopedAutomations, activeBackend.id],
  );

  const toggleScopedAutomation = useCallback(
    (ruleId: string, backendId = activeBackend.id) => {
      setScopedAutomations(
        (prev) => prev.map((rule) => (rule.id === ruleId ? { ...rule, enabled: !rule.enabled } : rule)),
        backendId,
      );
    },
    [setScopedAutomations, activeBackend.id],
  );

  const removeScopedAutomation = useCallback(
    (ruleId: string, backendId = activeBackend.id) => {
      setScopedAutomations((prev) => prev.filter((rule) => rule.id !== ruleId), backendId);
    },
    [setScopedAutomations, activeBackend.id],
  );

  return {
    activeBackendId: activeBackend.id,
    activeBackend,
    profiles: snapshot.profiles,
    scopes: snapshot.scopes,
    activeScope,
    hasExplicitLocalCycleMode,
    activeKey: getBackendKey(activeBackend.id),
    getScopedState,
    addBackend,
    selectBackend,
    removeBackend,
    getBackendKey,
    hasBackendKey,
    setBackendKey,
    clearBackendKey,
    updateScopedSettings,
    setCustomFlag,
    updateScopedLlm,
    setScopedMcp,
    toggleScopedMcpTrusted,
    addScopedMcpServer,
    removeScopedMcpServer,
    setScopedAutomations,
    addScopedAutomation,
    toggleScopedAutomation,
    removeScopedAutomation,
  };
}

export type BackendsRegistry = ReturnType<typeof useBackendsRegistry>;
