// Session presets (contract 1 manifest, contract 4 IPC). Only the typed bridge path: main runs
// `sqwidix presets …` and returns whitelisted DTOs. Save requests have no key fields by construction.
import type { PresetApplyResult, PresetArchiveChoice, PresetImportResult, PresetSaveRequest, PresetSummary } from "../../shared/presets";
import type { DesktopClient } from "./client";

export type { PresetApplyResult, PresetArchiveChoice, PresetImportResult, PresetLayer, PresetSaveRequest, PresetSummary } from "../../shared/presets";
export { PRESET_LAYERS, PRESET_FILE_MODES } from "../../shared/presets";

export function presets(client: DesktopClient) {
  return {
    async list(): Promise<PresetSummary[]> {
      const frame = await client.invokeFrame("presets.list");
      return Array.isArray(frame.presets) ? (frame.presets as PresetSummary[]) : [];
    },
    async show(slug: string): Promise<PresetSummary> {
      const frame = await client.invokeFrame("presets.show", { presetSlug: slug });
      return frame.preset as PresetSummary;
    },
    async save(request: PresetSaveRequest): Promise<PresetSummary> {
      const params: Record<string, unknown> = { presetName: request.name };
      if (request.sessionId !== undefined) params.sessionId = request.sessionId;
      if (request.turn !== undefined) params.turn = request.turn;
      if (request.layers !== undefined) params.presetLayers = request.layers;
      if (request.files !== undefined) params.presetFiles = request.files;
      const frame = await client.invokeFrame("presets.save", params);
      return frame.preset as PresetSummary;
    },
    /** Applies into the bound project folder; main asks for a native confirmation first. Null when declined. */
    async apply(slug: string, projectFolderId: string): Promise<PresetApplyResult | null> {
      const frame = await client.confirmedFrame("presets.apply", { presetSlug: slug }, projectFolderId);
      if (!frame) return null;
      return { slug: String(frame.slug), session: typeof frame.session === "string" ? frame.session : null,
        warnings: Array.isArray(frame.warnings) ? frame.warnings.filter((w): w is string => typeof w === "string") : [] };
    },
    /** Native confirmation first; false when declined. */
    async delete(slug: string): Promise<boolean> {
      const frame = await client.confirmedFrame("presets.delete", { presetSlug: slug });
      return frame?.deleted === true;
    },
    /** IPC 5 (W049-09): opens native file picker in main and returns opaque token + metadata (no path). */
    async chooseArchive(): Promise<PresetArchiveChoice | null> {
      const data = await client.rpc<PresetArchiveChoice | null>({ type: "preset.chooseArchive" });
      return data ?? null;
    },
    /** IPC 5 (W049-09): imports a previously chosen archive after native owner confirmation. Null when declined. */
    async importArchive(archiveId: string, trust: boolean): Promise<PresetImportResult | null> {
      const frame = await client.confirmedFrame("presets.import", {
        archiveId,
        ...(trust ? { presetImportTrust: true } : {}),
      });
      if (!frame) return null;
      return {
        preset: frame.preset as PresetSummary,
        trusted: frame.trusted === true,
        warnings: Array.isArray(frame.warnings) ? frame.warnings.filter((w): w is string => typeof w === "string") : [],
      };
    },
  };
}

export type PresetsApi = ReturnType<typeof presets>;
