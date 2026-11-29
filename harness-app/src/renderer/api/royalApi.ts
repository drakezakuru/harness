// Chief/royal session, chat, plan and task clients. Every method resolves a real catalog action id through DesktopClient;
// there is no URL, fetch or hand-written route anywhere in the renderer.
import type { DesktopClient, ParityOptions } from "./client";

export interface Row {
  [key: string]: unknown;
}

export function royalApi(client: DesktopClient) {
  return {
    conductor: () => client.parityData<Row>("chief.conductor"),
    messages: (session_id: string) => client.parityData<Row>("chat.messages", { session_id }),
    send: (session_id: string, text: string, confirm_mode?: string) =>
      client.parityData<Row>("chat.send", { session_id, text, ...(confirm_mode ? { confirm_mode } : {}) }, { confirmed: true }),
    dryRun: (plan_id: string) => client.parityData<Row>("plan.dry_run", { plan_id }, { confirmed: true }),
    launch: (plan_id: string) => client.parityData<Row>("plan.launch", { plan_id }, { confirmed: true }),
    reject: (plan_id: string) => client.parityData<Row>("plan.reject", { plan_id }, { confirmed: true }),
    tasks: (params: Record<string, unknown> = {}) => client.parityData<Row>("task.list", params),
    tree: (task_id: string) => client.parityData<Row>("task.tree", { task_id }),
    events: (task_id: string, params: Record<string, unknown> = {}) => client.parityData<Row>("task.events", { task_id, ...params }),
    question: (task_id: string) => client.parityData<Row>("task.question", { task_id }),
    answer: (task_id: string, question_id: string, payload: { choice_id?: string; text?: string }, opts: ParityOptions = {}) =>
      client.parityData<Row>("task.answer", { task_id, question_id, ...payload }, { ...opts, confirmed: true }),
    steer: (task_id: string, text: string, opts: ParityOptions & { kind?: string; override_id?: string } = {}) =>
      client.parityData<Row>("task.steer", {
        task_id, text, ...(opts.kind ? { kind: opts.kind } : {}), ...(opts.override_id ? { override_id: opts.override_id } : {}),
      }, { ...opts, confirmed: true }),
    asks: () => client.parityData<Row>("asks.list"),
    approvals: (params: Record<string, unknown> = {}) => client.parityData<Row>("approvals.list", params),
    decide: (approval: Row, decision: string, opts: ParityOptions = {}) =>
      client.parityData<Row>("approvals.decide", { approval_id: approval.approval_id, decision }, { ...opts, confirmed: true }),
  };
}

export type RoyalApi = ReturnType<typeof royalApi>;
