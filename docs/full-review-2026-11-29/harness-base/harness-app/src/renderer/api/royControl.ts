// Server control client: worker start/stop/restart, the whitelisted check presets and workspace cleanup/rollback.
// Mutating actions are always wrapped through the catalog-checked confirmation path.
import type { DesktopClient, ParityOptions } from "./client";
import type { Row } from "./royalApi";

export const PRESETS = ["pytest", "typecheck", "test", "build", "git-status", "git-diff"] as const;
export type Preset = (typeof PRESETS)[number];

export function royControl(client: DesktopClient) {
  return {
    worker: (server_id: string, action: "start" | "stop" | "restart", opts: ParityOptions = {}) =>
      client.parityData<Row>("node.worker", { server_id, action }, { ...opts, confirmed: true }),
    check: (server_id: string, preset: Preset, opts: ParityOptions & { workspace_revision?: string; run_id?: string } = {}) =>
      client.parityData<Row>("node.check", {
        server_id, preset,
        ...(opts.workspace_revision ? { workspace_revision: opts.workspace_revision } : {}),
        ...(opts.run_id ? { run_id: opts.run_id } : {}),
      }, { ...opts, confirmed: true }),
    cleanupPreview: (server_id: string, keep?: number) =>
      client.parityData<Row>("node.cleanup.preview", { server_id, ...(keep !== undefined ? { keep } : {}) }, { confirmed: true }),
    cleanupExecute: (operation_id: string, preview_digest: string, opts: ParityOptions = {}) =>
      client.parityData<Row>("node.cleanup.execute", { operation_id, preview_digest }, { ...opts, confirmed: true }),
    captureRollback: (reason: string, domains: string[], opts: ParityOptions = {}) =>
      client.parityData<Row>("rollback.capture", { reason, domains }, { ...opts, confirmed: true }),
    revertRollback: (rollback_point_id: string, opts: ParityOptions = {}) =>
      client.parityData<Row>("rollback.revert", { rollback_point_id }, { ...opts, confirmed: true }),
    /** The local CLI doctor is an allowlisted bridge operation, not a catalog action. */
    doctor: () => client.invoke("doctor"),
  };
}

export type RoyControl = ReturnType<typeof royControl>;
