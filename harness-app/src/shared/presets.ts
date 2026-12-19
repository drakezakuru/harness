// Session presets over IPC (contract 1 manifest, contract 4 `presets.list|show|save|apply|delete`).
// The renderer sees only this whitelisted DTO: no absolute paths, no key material (`secrets_policy = "refs_only"`).
import { ContractError } from "./errors";

export const PRESET_LAYERS = ["conversation", "instructions", "settings", "files", "desktop"] as const;
export type PresetLayer = (typeof PRESET_LAYERS)[number];
export const PRESET_FILE_MODES = ["manifest", "snapshot"] as const;
export type PresetFileMode = (typeof PRESET_FILE_MODES)[number];

/** Preset slug as stored under `~/.sqwidix/presets/<slug>/` (no separators, no leading dot or dash). */
export const PRESET_SLUG_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
/** Session identifiers the core accepts for `--from`. */
export const SESSION_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
export const MAX_PRESET_NAME_CHARS = 80;
export const MAX_PRESET_TURN = 100_000;
export const MAX_PRESET_ARCHIVE_BYTES = 20 * 1024 * 1024;
export const PRESET_ARCHIVE_EXT_RE = /\.(tar\.gz|tgz|tar)$/i;

/** Returned by `preset.chooseArchive` — never includes the absolute host path. */
export interface PresetArchiveChoice {
  archiveId: string;
  fileName: string;
  sizeBytes: number;
}

export interface PresetImportResult {
  preset: PresetSummary;
  trusted: boolean;
  warnings: string[];
}

export interface PresetLayerInfo {
  included: boolean;
  mode?: string;
  sha256?: string;
}

export interface PresetSummary {
  slug: string;
  name: string;
  createdAt: string | null;
  source: { sessionId: string | null; turn: number | null };
  layers: Partial<Record<PresetLayer, PresetLayerInfo>>;
  secretsPolicy: "refs_only";
  /** Imported preset that still needs `apply --trust` in the CLI. */
  untrusted: boolean;
}

export interface PresetSaveRequest {
  name: string;
  sessionId?: string;
  turn?: number;
  layers?: PresetLayer[];
  files?: PresetFileMode;
}

export interface PresetApplyResult {
  slug: string;
  session: string | null;
  warnings: string[];
}

export function isPresetLayer(value: unknown): value is PresetLayer {
  return typeof value === "string" && (PRESET_LAYERS as readonly string[]).includes(value);
}

export function parsePresetName(value: unknown): string {
  if (typeof value !== "string") {
    throw new ContractError("invalid_request", "invalid_param", "presetName: text expected");
  }
  const name = value.trim();
  if (!name || [...name].length > MAX_PRESET_NAME_CHARS || /[\x00-\x1f\x7f/\\]/.test(name) || name.startsWith("-") || name.startsWith(".")) {
    throw new ContractError(
      "invalid_request",
      "invalid_param",
      `presetName: 1..${MAX_PRESET_NAME_CHARS} characters without control characters, slashes or a leading dash/dot`,
    );
  }
  return name;
}

export function parsePresetSlug(value: unknown): string {
  if (typeof value !== "string" || !PRESET_SLUG_RE.test(value)) {
    throw new ContractError("invalid_request", "invalid_param", "presetSlug: preset slug expected");
  }
  return value;
}

export function parsePresetLayers(value: unknown): PresetLayer[] {
  if (!Array.isArray(value) || value.length === 0 || value.length > PRESET_LAYERS.length) {
    throw new ContractError("invalid_request", "invalid_param", `presetLayers: non-empty list of ${PRESET_LAYERS.join(", ")} expected`);
  }
  const seen = new Set<PresetLayer>();
  for (const layer of value) {
    if (!isPresetLayer(layer) || seen.has(layer)) {
      throw new ContractError("invalid_request", "invalid_param", `presetLayers: unknown or duplicate layer ${String(layer)}`);
    }
    seen.add(layer);
  }
  return PRESET_LAYERS.filter((layer) => seen.has(layer));
}

const str = (value: unknown): string | null => (typeof value === "string" ? value : null);

/** Whitelist one preset row from CLI JSON (`preset.json` v1 or a list row). Unknown fields never cross IPC. */
export function presetFromWire(raw: unknown): PresetSummary | null {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;
  const row = raw as Record<string, unknown>;
  const slug = str(row["slug"]) ?? str(row["name"]);
  if (!slug || !PRESET_SLUG_RE.test(slug)) return null;
  const source = typeof row["source"] === "object" && row["source"] !== null ? (row["source"] as Record<string, unknown>) : {};
  const sessionId = str(source["session_id"]) ?? str(source["sessionId"]);
  const turn = source["turn"];
  const layers: Partial<Record<PresetLayer, PresetLayerInfo>> = {};
  const rawLayers = row["layers"];
  if (typeof rawLayers === "object" && rawLayers !== null && !Array.isArray(rawLayers)) {
    for (const layer of PRESET_LAYERS) {
      const info = (rawLayers as Record<string, unknown>)[layer];
      if (typeof info !== "object" || info === null) continue;
      const rec = info as Record<string, unknown>;
      const sha = str(rec["sha256"]);
      layers[layer] = {
        included: rec["included"] === true,
        ...(str(rec["mode"]) && /^[a-z_]{1,32}$/.test(str(rec["mode"])!) ? { mode: str(rec["mode"])! } : {}),
        ...(sha && /^[0-9a-f]{64}$/.test(sha) ? { sha256: sha } : {}),
      };
    }
  } else if (Array.isArray(rawLayers)) {
    for (const layer of rawLayers) if (isPresetLayer(layer)) layers[layer] = { included: true };
  }
  return {
    slug,
    name: (str(row["name"]) ?? slug).slice(0, 200),
    createdAt: str(row["created_at"]) ?? str(row["createdAt"]),
    source: {
      sessionId: sessionId && SESSION_ID_RE.test(sessionId) ? sessionId : null,
      turn: typeof turn === "number" && Number.isSafeInteger(turn) && turn >= 0 ? turn : null,
    },
    layers,
    secretsPolicy: "refs_only",
    untrusted: row["trusted"] === false || row["untrusted"] === true || row["read_only"] === true ||
      row["trust"] === "imported_untrusted",
  };
}
