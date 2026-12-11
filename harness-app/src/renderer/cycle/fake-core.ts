import type {
  CycleDraft,
  CycleFinding,
  CycleRunSnapshot,
  CycleStage,
  PendingPermissionRequest,
  PendingQuestion,
  PermissionDecision,
  PlanReadyInfo,
} from "./types";

export interface FakeScenarioHooks {
  emitStage?: boolean;
  emitQuestion?: boolean;
  emitPermission?: boolean;
  permissionRisk?: "low" | "medium" | "high";
  emitBudgetWarning?: boolean;
  triggerBudgetFuse?: boolean;
  emitProviderFailover?: boolean;
  verificationStatus?: "pass" | "real_fail" | "timeout" | "infra" | "flaky";
  deferInterrupt?: boolean;
  autoCompleteMs?: number;
}

/**
 * Deterministic in-memory `FakeCycleTransport` (`Phase 0.5`):
 * simulates every `PROTOCOL.md` state and card without writing to disk, spawning processes, or touching the network.
 */
export class FakeCycleTransport {
  private readonly runs = new Map<string, CycleRunSnapshot>();
  private readonly hooks = new Map<string, FakeScenarioHooks>();
  private listeners = new Set<(cycles: CycleRunSnapshot[]) => void>();
  private seqCounter = 1;

  subscribe(listener: (cycles: CycleRunSnapshot[]) => void): () => void {
    this.listeners.add(listener);
    listener(this.listAll());
    return () => this.listeners.delete(listener);
  }

  private notify(): void {
    const snap = this.listAll();
    for (const listener of this.listeners) listener(snap);
  }

  listAll(): CycleRunSnapshot[] {
    return [...this.runs.values()].map((r) => ({ ...r }));
  }

  startCycle(args: {
    cycleId: string;
    folderId: string;
    folderToken: string;
    folderName: string;
    draft: CycleDraft;
    scenario?: FakeScenarioHooks;
  }): CycleRunSnapshot {
    const existingActive = [...this.runs.values()].find(
      (r) =>
        r.folderId === args.folderId &&
        !["stopped", "completed", "error", "crashed"].includes(r.state),
    );
    if (existingActive) {
      throw new Error("cycle_active: another cycle is active in this folder");
    }

    const sc = args.scenario ?? {};
    this.hooks.set(args.cycleId, sc);

    const stages: CycleStage[] = sc.emitStage
      ? [
          { id: "inspect", index: 1, total: 2, title: "Inspect workspace", status: "running" },
          { id: "verify", index: 2, total: 2, title: "Verify & report", status: "pending" },
        ]
      : [];

    const snapshot: CycleRunSnapshot = {
      cycle: args.cycleId,
      folderId: args.folderId,
      folderToken: args.folderToken,
      folderName: args.folderName,
      goal: args.draft.goal,
      preset: args.draft.preset,
      permission: args.draft.permission,
      network: args.draft.network,
      state: args.draft.planBeforeEdit ? "waiting_plan" : "running",
      partial: false,
      aborted: false,
      step: 1,
      lastSeq: ++this.seqCounter,
      stages,
      activeStageId: stages[0]?.id ?? null,
      steps: [{ step: 1, action: "read", phase: "completed", note: "Fake-core read workspace overview" }],
      subagents: [
        {
          child_id: `${args.cycleId}.1`,
          parent: "root",
          role: args.draft.role,
          goal: `Analyze: ${args.draft.goal.slice(0, 60)}`,
          background: false,
          state: "running",
        },
      ],
      pendingPlan: args.draft.planBeforeEdit
        ? {
            plan_id: `pl-${args.cycleId}`,
            summary: `Read-only pre-plan for ${args.draft.preset}: inspect targets and verify tests.`,
            files_planned: ["src/app.ts", "tests/app.test.ts"],
            risks: ["Fake simulation preview — no files modified"],
          }
        : null,
      pendingQuestions: sc.emitQuestion
        ? [
            {
              question_id: `q-${args.cycleId}-1`,
              text: "Which persistence target should this simulation model?",
              options: [
                { id: "local", label: "localStorage" },
                { id: "memory", label: "In-memory store", description: "ephemeral demo state" },
              ],
              default: "local",
              why: "Fake question contract check",
              step: 1,
              stage_id: stages[0]?.id ?? null,
              branch: "main",
              source: "root",
            },
          ]
        : [],
      pendingPermission: sc.emitPermission
        ? {
            permission_id: `perm-${args.cycleId}-1`,
            action: sc.permissionRisk === "high" ? "write" : "verify",
            reason: "Simulated permission request",
            risk: sc.permissionRisk ?? "medium",
            files: ["src/example.ts"],
            expires_at: new Date(Date.now() + 120_000).toISOString(),
          }
        : null,
      findings: [
        {
          finding_id: `f-${args.cycleId}-1`,
          severity: "medium",
          title: "Simulated unguarded edge case",
          reason: "Example finding produced by FakeCycleTransport.",
          file: "src/app.ts",
          line_start: 14,
          line_end: 18,
          verified_location: true,
          source_role: args.draft.role,
          status: "open",
        },
      ],
      evidence: [
        {
          check_id: "unit",
          status: sc.verificationStatus ?? "pass",
          exit_code: (sc.verificationStatus ?? "pass") === "pass" ? 0 : 1,
          error_code: sc.verificationStatus && sc.verificationStatus !== "pass" ? sc.verificationStatus : "",
        },
      ],
      notChecked: sc.verificationStatus === "pass" ? [] : ["integration"],
      usage: { tokens_in: 420, tokens_out: 180, usd: args.draft.usageTracked ? 0.012 : null, tracked: args.draft.usageTracked },
      budgetWarning: sc.emitBudgetWarning ? { pct: 82, limit_kind: "tokens", threshold: 80 } : null,
      rewindPoints: [
        { id: "before_cycle", labelEn: "Before cycle", labelRu: "До цикла", step: 0, kind: "before_cycle" },
        { id: "last_checkpoint", labelEn: "Last checkpoint (step 1)", labelRu: "Последний checkpoint (шаг 1)", step: 1, kind: "last_checkpoint" },
      ],
      modelsUsed: ["fake/local-sim"],
    };

    if (snapshot.pendingQuestions.length > 0 && !args.draft.planBeforeEdit) {
      snapshot.state = "waiting_user";
    } else if (snapshot.pendingPermission && !args.draft.planBeforeEdit) {
      snapshot.state = "waiting_permission";
    }

    if (sc.triggerBudgetFuse) {
      snapshot.state = "stopped";
      snapshot.partial = true;
      snapshot.stopReason = "budget_exceeded";
    }

    this.runs.set(args.cycleId, snapshot);
    this.notify();
    return { ...snapshot };
  }

  approvePlan(cycleId: string, decision: "approve" | "revise", note?: string): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    if (r.permission === "read_only") throw new Error("forbidden: plan.approve forbidden in read_only");
    if (r.state !== "waiting_plan") throw new Error("invalid_request: not waiting_plan");
    r.pendingPlan = null;
    r.state = "running";
    r.step += 1;
    r.lastSeq += 1;
    r.lastUserDecision = decision === "revise" ? { kind: "plan_revise", step: r.step } : null;
    r.steps.push({
      step: r.step,
      action: decision === "approve" ? "plan.approve" : "plan.revise",
      phase: "completed",
      note: note ?? (decision === "approve" ? "Pre-plan approved" : "Returned for revision"),
    });
    this.notify();
    return { ...r };
  }

  answerQuestion(cycleId: string, questionId: string, answer: { optionId?: string; text?: string }): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    const q = r.pendingQuestions.find((item) => item.question_id === questionId);
    if (!q) throw new Error("question_not_found");
    if (Boolean(answer.optionId) === Boolean(answer.text?.trim())) {
      throw new Error("invalid_answer");
    }
    r.pendingQuestions = r.pendingQuestions.filter((item) => item.question_id !== questionId);
    r.step += 1;
    r.lastSeq += 1;
    r.steps.push({
      step: r.step,
      action: "question.answered",
      phase: "completed",
      note: answer.optionId ?? answer.text,
    });
    if (r.pendingQuestions.length === 0) {
      r.state = r.pendingPermission ? "waiting_permission" : "running";
    }
    this.notify();
    return { ...r };
  }

  resolvePermission(
    cycleId: string,
    permissionId: string,
    decision: PermissionDecision,
    note?: string,
  ): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r || !r.pendingPermission || r.pendingPermission.permission_id !== permissionId) {
      throw new Error("permission_not_found");
    }
    if (r.pendingPermission.risk === "high" && (decision === "allow_session" || decision === "allow_project")) {
      throw new Error("forbidden: high-risk permissions allow only allow_once or deny");
    }
    if (note && decision !== "deny") {
      throw new Error("invalid_request: note allowed only on deny");
    }
    r.pendingPermission = null;
    r.state = "running";
    r.step += 1;
    r.lastSeq += 1;
    r.lastUserDecision = decision === "deny" ? { kind: "permission_denied", step: r.step } : null;
    r.steps.push({
      step: r.step,
      action: "permission.resolved",
      phase: "completed",
      note: `${decision}${note ? `: ${note}` : ""}`,
    });
    this.notify();
    return { ...r };
  }

  steer(cycleId: string, text: string): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    if (["stopped", "completed", "error", "crashed"].includes(r.state)) {
      throw new Error("cycle_terminal");
    }
    r.step += 1;
    r.lastSeq += 1;
    if (r.state === "waiting_plan") r.state = "running";
    r.steps.push({ step: r.step, action: "steer", phase: "completed", note: text.slice(0, 120) });
    this.notify();
    return { ...r };
  }

  triageFinding(cycleId: string, findingId: string, action: "fix" | "dismiss" | "clarify", note?: string): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    const target = r.findings.find((f) => f.finding_id === findingId);
    if (!target) throw new Error("invalid_request: finding not found");
    if (action === "fix" && (r.permission === "read_only" || r.state === "waiting_plan" || !target.verified_location)) {
      throw new Error("forbidden: fix disallowed");
    }
    target.status = action === "fix" ? "fixed" : action === "dismiss" ? "dismissed" : "clarify";
    if (note) {
      r.steps.push({ step: r.step, action: "findings.triage", phase: "completed", note: `${findingId}: ${action}` });
    }
    this.notify();
    return { ...r };
  }

  updateLimits(cycleId: string, extraTokens: number): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    r.budgetWarning = null;
    r.step += 1;
    r.steps.push({ step: r.step, action: "limits.update", phase: "completed", note: `+${extraTokens} tokens` });
    this.notify();
    return { ...r };
  }

  stop(cycleId: string, mode: "graceful" | "interrupt" = "graceful"): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    const sc = this.hooks.get(cycleId);
    r.state = "stopped";
    r.partial = true;
    r.stopReason = mode === "interrupt" && !sc?.deferInterrupt ? "interrupt" : "user";
    r.aborted = mode === "interrupt" && !sc?.deferInterrupt;
    r.effect = r.aborted ? "none" : "applied";
    r.subagents = r.subagents.map((sa) => (sa.state === "running" ? { ...sa, state: "stopped" } : sa));
    r.pendingQuestions = [];
    r.pendingPermission = null;
    r.isPausedWithCheckpoint = true;
    this.notify();
    return { ...r };
  }

  stopAll(): void {
    for (const r of this.runs.values()) {
      if (!["stopped", "completed", "error", "crashed"].includes(r.state)) {
        this.stop(r.cycle, "graceful");
      }
    }
  }

  complete(cycleId: string): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    r.state = "completed";
    r.partial = false;
    r.stopReason = "finish";
    r.stages = r.stages.map((s) => ({ ...s, status: "done" }));
    r.subagents = r.subagents.map((sa) => (sa.state === "running" ? { ...sa, state: "completed" } : sa));
    this.notify();
    return { ...r };
  }

  simulateCrash(cycleId: string): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    r.state = "crashed";
    r.partial = true;
    r.stopReason = "crash";
    r.recoveredWarning = "Previous cycle exited unexpectedly; recovered at checkpoint step 1.";
    r.isPausedWithCheckpoint = false;
    this.notify();
    return { ...r };
  }

  enqueuePlanReady(cycleId: string, plan: PlanReadyInfo): void {
    const r = this.runs.get(cycleId);
    if (!r) return;
    r.pendingPlan = plan;
    r.state = "waiting_plan";
    this.notify();
  }

  pushQuestion(cycleId: string, q: PendingQuestion): void {
    const r = this.runs.get(cycleId);
    if (!r) return;
    r.pendingQuestions.push(q);
    if (r.state !== "waiting_plan") r.state = "waiting_user";
    this.notify();
  }

  pushPermission(cycleId: string, p: PendingPermissionRequest): void {
    const r = this.runs.get(cycleId);
    if (!r) return;
    r.pendingPermission = p;
    if (r.state === "running") r.state = "waiting_permission";
    this.notify();
  }

  pushFinding(cycleId: string, f: CycleFinding): void {
    const r = this.runs.get(cycleId);
    if (!r) return;
    r.findings.push(f);
    this.notify();
  }
}
