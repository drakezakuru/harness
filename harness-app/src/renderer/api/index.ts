// One typed API surface for the renderer. Every client here shares DesktopClient: the single, guarded IPC path.
import { DesktopClient, type DesktopApiLike } from "./client";
import { api } from "./api";
import { budget } from "./budget";
import { cycleApi } from "./cycle";
import { findings } from "./findings";
import { presets } from "./presets";
import { royalApi } from "./royalApi";
import { royControl } from "./royControl";
import { subagents } from "./subagents";

export function createApis(desktop: DesktopApiLike) {
  const client = new DesktopClient(desktop);
  return {
    client,
    royalApi: royalApi(client),
    api: api(client),
    royControl: royControl(client),
    findings: findings(client),
    budget: budget(client),
    cycle: cycleApi(client),
    presets: presets(client),
    subagents: subagents(client),
  };
}

export type Apis = ReturnType<typeof createApis>;
export { DesktopClient, RpcError, newId } from "./client";
export { Catalog, CatalogError, operationFor, isParityOperation } from "./catalog";
export type { DesktopApiLike, ParityOptions } from "./client";
export type { CatalogAction, CatalogFrame, ParityOperation } from "./catalog";
export { cycleApi, launchParams } from "./cycle";
export type { CycleApi, CycleStartOptions, CycleStartResult } from "./cycle";
export { presets } from "./presets";
export type { PresetsApi } from "./presets";
export { subagents } from "./subagents";
export type { SubagentsApi } from "./subagents";
