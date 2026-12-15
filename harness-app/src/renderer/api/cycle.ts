// Contract 4 (0.1.4.6): chat-first cycle launch. The message text is the goal; there is no form, role,
// preset or permission on the wire. `project` is the bound folder id (IPC `folderId`). Main issues the
// single-use launch grant and derives the sidecar permission from approval + phase.
import type { CycleLaunch, CycleLaunchParams } from "../../shared/cycle-launch";
import { normalizeLaunchParams } from "../../shared/cycle-launch";
import type { CliFrame } from "../../shared/ipc";
import type { DesktopClient } from "./client";

export interface CycleStartOptions {
  /** Explicit cycle id (resume, or a client-chosen id). */
  cycle?: string;
  resume?: boolean;
}

export interface CycleStartResult {
  streamId: string;
  grant: CliFrame;
}

/** Wire params of `cycle.grant` / `cycle.start` (validated locally with the same rules main uses). */
export function launchParams(launch: CycleLaunch | CycleLaunchParams): Record<string, unknown> {
  const n = normalizeLaunchParams(launch as unknown as Record<string, unknown>);
  return {
    text: n.text,
    approval: n.approval,
    phase: n.phase,
    ...(n.budget.seconds || n.budget.steps ? { budget: n.budget } : {}),
    ...(n.model ? { model: n.model } : {}),
  };
}

export function cycleApi(client: DesktopClient) {
  return {
    /** `cycle.start({text, approval, phase, budget, model, project})`: grant, then the start stream. */
    async start(launch: CycleLaunch, opts: CycleStartOptions = {}): Promise<CycleStartResult> {
      if (!launch.project) throw new Error("cycle.start: choose a project folder first");
      const params = launchParams(launch);
      const grant = await client.invokeFrame("cycle.grant", params, launch.project);
      const { streamId } = await client.startStream("cycle.start", {
        ...params,
        ...(opts.cycle ? { cycle: opts.cycle } : {}),
        ...(opts.resume ? { resume: true } : {}),
      }, launch.project);
      return { streamId, grant };
    },
  };
}

export type CycleApi = ReturnType<typeof cycleApi>;
