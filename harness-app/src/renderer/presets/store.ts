// Session presets in the renderer (W046-04 UI): one list shared by the empty-screen cards, the sidebar group,
// the settings page and the save dialog. Native data goes only through IPC (`renderer/api/presets.ts` → CLI);
// the web preview (no Electron bridge) keeps an in-memory demo list from the approved mock-ups.
import { useCallback, useEffect, useSyncExternalStore } from "react";
import { presets as presetsApi, type PresetApplyResult, type PresetArchiveChoice, type PresetImportResult, type PresetSaveRequest, type PresetSummary } from "../api/presets";
import type { DesktopClient } from "../api/client";
import { messages } from "../i18n/messages";
import { useI18n, type Language } from "../i18n";

export type { PresetApplyResult, PresetArchiveChoice, PresetImportResult, PresetSaveRequest, PresetSummary };

/**
 * The core's slug rule (`session_presets.slugify`), mirrored for the web preview only: lower case, every run
 * of characters outside `[a-z0-9_-]` becomes `-`; a name without Latin letters or digits gets the stable
 * `preset-<sha256[:10]>`. Native presets arrive with their slug from the core and never go through here.
 */
export function presetSlug(name: string): string {
  const trimmed = name.trim();
  const slug = trimmed.toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^[-_]+|[-_]+$/g, "").slice(0, 64);
  if (slug && /^[a-z0-9][a-z0-9_-]*$/.test(slug)) return slug;
  let hash = 0;
  for (let i = 0; i < trimmed.length; i++) hash = (hash * 31 + trimmed.charCodeAt(i)) >>> 0;
  return `preview-${hash.toString(16).padStart(8, "0")}`;
}

const demoPreset = (slug: string, name: string, createdAt: string, turn: number | null,
  layers: PresetSummary["layers"]): PresetSummary => ({
  slug, name, createdAt, source: { sessionId: null, turn }, layers, secretsPolicy: "refs_only", untrusted: false,
});

/** Web preview presets (mock-up `empty`): never written anywhere. Slugs follow `presetSlug`, as the core would. */
export const DEMO_PRESETS: readonly PresetSummary[] = [
  demoPreset(presetSlug("Ревью релиза · полный контекст"), "Ревью релиза · полный контекст", "2026-12-13T10:00:00Z", 42, {
    conversation: { included: true, mode: "full" }, instructions: { included: true }, settings: { included: true },
    files: { included: true, mode: "manifest" }, desktop: { included: true },
  }),
  demoPreset(presetSlug("Ночной рефакторинг"), "Ночной рефакторинг", "2026-12-12T22:00:00Z", null, {
    conversation: { included: true, mode: "summary" }, instructions: { included: true }, settings: { included: true },
    files: { included: true, mode: "manifest" }, desktop: { included: false },
  }),
];

type State = { status: "idle" | "loading" | "ready" | "error"; items: PresetSummary[]; error: string | null };
type Store = { state: State; listeners: Set<() => void>; client: DesktopClient | null };

const stores = new WeakMap<object, Store>();
const demoKey = {};
let demoItems: PresetSummary[] = [...DEMO_PRESETS];

function storeFor(client: DesktopClient | null): Store {
  const key = client ?? demoKey;
  let store = stores.get(key);
  if (!store) {
    store = { state: client ? { status: "idle", items: [], error: null } : { status: "ready", items: demoItems, error: null }, listeners: new Set(), client };
    stores.set(key, store);
  }
  return store;
}
function setState(store: Store, next: Partial<State>) {
  store.state = { ...store.state, ...next };
  for (const fn of store.listeners) fn();
}

const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e));

async function reload(store: Store) {
  if (!store.client) { setState(store, { status: "ready", items: demoItems, error: null }); return; }
  setState(store, { status: "loading", error: null });
  try {
    const items = await presetsApi(store.client).list();
    setState(store, { status: "ready", items, error: null });
  } catch (e) {
    setState(store, { status: "error", error: errorText(e) });
  }
}

/** Test hook: restore the demo list. */
export function resetDemoPresets() {
  demoItems = [...DEMO_PRESETS];
  const store = stores.get(demoKey);
  if (store) setState(store, { status: "ready", items: demoItems, error: null });
}

export class PresetFolderRequired extends Error {
  constructor() { super("folder_required"); }
}

export function usePresets(client: DesktopClient | null) {
  const store = storeFor(client);
  const { language } = useI18n();
  const state = useSyncExternalStore(
    (fn) => { store.listeners.add(fn); return () => store.listeners.delete(fn); },
    () => store.state,
    () => store.state,
  );
  useEffect(() => {
    if (store.state.status === "idle") void reload(store);
  }, [store]);

  const save = useCallback(async (request: PresetSaveRequest): Promise<PresetSummary> => {
    if (!store.client) {
      const slug = presetSlug(request.name);
      const layers: PresetSummary["layers"] = {};
      for (const layer of request.layers ?? ["conversation", "instructions", "settings", "files", "desktop"]) {
        layers[layer] = { included: true, ...(layer === "files" ? { mode: request.files ?? "manifest" } : {}) };
      }
      const existing = demoItems.find((p) => p.slug === slug);
      // As the core: the slug comes from the name, so saving over an existing slug needs `--force` — which the
      // bridge does not offer. The preview refuses it the same way instead of silently overwriting.
      if (existing) throw new Error(messages["presets.exists"][language]);
      const row = demoPreset(slug, request.name, new Date().toISOString(), request.turn ?? null, layers);
      demoItems = [row, ...demoItems];
      setState(store, { items: demoItems });
      return row;
    }
    const saved = await presetsApi(store.client).save(request);
    await reload(store);
    return saved;
  }, [store, language]);

  /** Applies a preset into the bound folder (native confirmation in main). Null when declined or in the preview. */
  const apply = useCallback(async (slug: string, folderId: string | null): Promise<PresetApplyResult | null> => {
    if (!store.client) return { slug, session: null, warnings: [] };
    if (!folderId) throw new PresetFolderRequired();
    return presetsApi(store.client).apply(slug, folderId);
  }, [store]);

  const remove = useCallback(async (slug: string): Promise<boolean> => {
    if (!store.client) {
      demoItems = demoItems.filter((p) => p.slug !== slug);
      setState(store, { items: demoItems });
      return true;
    }
    const ok = await presetsApi(store.client).delete(slug);
    if (ok) await reload(store);
    return ok;
  }, [store]);

  const chooseArchive = useCallback(async (): Promise<PresetArchiveChoice | null> => {
    if (!store.client) return null;
    return presetsApi(store.client).chooseArchive();
  }, [store]);

  const importArchive = useCallback(async (archiveId: string, trust: boolean): Promise<PresetImportResult | null> => {
    if (!store.client) return null;
    const result = await presetsApi(store.client).importArchive(archiveId, trust);
    if (result) await reload(store);
    return result;
  }, [store]);

  return { ...state, demo: !store.client, reload: () => reload(store), save, apply, remove, chooseArchive, importArchive };
}

const m = (key: keyof typeof messages, language: Language) => messages[key][language];

/** One-line card description: "conversation up to turn 42 · instructions · settings · files snapshot". */
export function describePreset(preset: PresetSummary, language: Language): string {
  const parts: string[] = [];
  const conv = preset.layers.conversation;
  if (conv?.included) {
    if (conv.mode === "summary") parts.push(m("presets.layer.summary", language));
    else if (preset.source.turn !== null) parts.push(m("presets.layer.conversationTo", language).replace("{turn}", String(preset.source.turn)));
    else parts.push(m("presets.layer.conversation", language));
  }
  if (preset.layers.instructions?.included) parts.push(m("presets.layer.instructionsShort", language));
  if (preset.layers.settings?.included) parts.push(m("presets.layer.settingsShort", language));
  if (preset.layers.files?.mode === "snapshot") parts.push(m("presets.layer.filesSnapshot", language));
  if (preset.layers.desktop?.included) parts.push(m("presets.layer.desktopShort", language));
  if (preset.untrusted) parts.push(m("presets.untrusted", language));
  return parts.join(" · ");
}

/** "2д" / "2d" relative age for the sidebar row. */
export function presetAge(createdAt: string | null, language: Language, now = Date.now()): string {
  if (!createdAt) return "";
  const ms = now - Date.parse(createdAt);
  if (!Number.isFinite(ms) || ms < 0) return "";
  const min = Math.floor(ms / 60_000), h = Math.floor(min / 60), d = Math.floor(h / 24);
  const ru = language === "ru";
  if (d > 0) return `${d}${ru ? "д" : "d"}`;
  if (h > 0) return `${h}${ru ? "ч" : "h"}`;
  return `${Math.max(min, 1)}${ru ? "м" : "m"}`;
}
