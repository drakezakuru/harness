import type { CycleRunSnapshot } from "./types";

export interface ContextActionCount {
  action: string;
  count: number;
}

/**
 * S134-28: facts for the Context X-Ray.
 *
 * This is a read-only view of what already reached the model and what the run
 * currently holds. It deliberately has no window size, percentage or threshold:
 * the provider is not required to report a context window, and Sqwidix applies
 * no token limit, so inventing a denominator here would be misleading (A20).
 */
export interface ContextXrayFacts {
  goalChars: number;
  goalWords: number;
  role: string;
  preset: string;
  permission: string;
  network: string;
  planBeforeEdit: boolean;
  turns: number;
  actions: ContextActionCount[];
  actionCount: number;
  stages: number;
  findings: number;
  checks: number;
  subagents: number;
  pending: number;
  tokensIn: number;
  tokensOut: number;
  usd: number | null;
  tracked: boolean;
  usageReported: boolean;
}

export function contextXrayFacts(run: CycleRunSnapshot): ContextXrayFacts {
  const counts = new Map<string, number>();
  for (const step of run.steps) {
    if (!step.action) continue;
    counts.set(step.action, (counts.get(step.action) ?? 0) + 1);
  }
  const actions = [...counts.entries()]
    .map(([action, count]) => ({ action, count }))
    .sort((a, b) => b.count - a.count || a.action.localeCompare(b.action));
  const turns = new Set(run.steps.map((step) => step.step)).size;
  const goalChars = run.goal.length;
  const tokensIn = Math.max(0, run.usage.tokens_in);
  const tokensOut = Math.max(0, run.usage.tokens_out);
  return {
    goalChars,
    goalWords: run.goal.trim() ? run.goal.trim().split(/\s+/u).length : 0,
    role: run.role || "lead",
    preset: run.preset,
    permission: run.permission,
    network: run.network,
    planBeforeEdit: Boolean(run.planBeforeEdit),
    turns,
    actions,
    actionCount: actions.reduce((sum, item) => sum + item.count, 0),
    stages: run.stages.length,
    findings: run.findings.length,
    checks: run.evidence.length,
    subagents: run.subagents.length,
    pending: run.pendingQuestions.length + (run.pendingPermission ? 1 : 0) + (run.pendingPlan ? 1 : 0),
    tokensIn,
    tokensOut,
    usd: run.usage.usd,
    tracked: run.usage.tracked,
    usageReported: tokensIn + tokensOut > 0 || run.usage.usd !== null,
  };
}
