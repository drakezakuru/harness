// Money & models clients: budget (incl. the finance composite), usage, tokens and limits — all typed catalog actions.
import type { DesktopClient, ParityOptions } from "./client";
import type { Row } from "./royalApi";

export function budget(client: DesktopClient) {
  return {
    get: () => client.parityData<Row>("budget.get"),
    view: (range = "24h") => client.parityData<Row>("budget.view", { range }),
    set: (scope: string, limit_usd: string, enabled: boolean, opts: ParityOptions = {}) =>
      client.parityData<Row>("budget.set", { scope, limit_usd, enabled }, { ...opts, confirmed: true }),
    settle: (operation_id: string, actual_cost_usd: string, opts: ParityOptions & { note?: string } = {}) =>
      client.parityData<Row>("budget.settle", {
        operation_id, actual_cost_usd, ...(opts.note ? { note: opts.note } : {}),
      }, { ...opts, confirmed: true }),
    usage: (params: Record<string, unknown> = {}) => client.parityData<Row>("usage.get", params),
    tokens: (params: Record<string, unknown> = {}) => client.parityData<Row>("tokens.get", params),
    limits: () => client.parityData<Row>("limits.get"),
  };
}

export type Budget = ReturnType<typeof budget>;
