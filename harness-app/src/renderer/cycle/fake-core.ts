import { permissionForLaunch } from "../../shared/cycle-launch";
import type {
  CycleLaunch,
  CycleFinding,
  CycleSubagent,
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
  /** Approved mock-up state to render on fake-core (0.1.4.6 screens `running`, `ask`, `approve`, plus `plan`). */
  mockup?: FakeMockupScreen;
}

/** Terminal transitions clear pending decisions just like `end()` in the real reducer. */
function clearPendingDecisions(r: CycleRunSnapshot): void {
  r.pendingPlan = null;
  r.pendingQuestions = [];
  r.pendingPermission = null;
  r.lastUserDecision = null;
}

export type FakeMockupScreen = "running" | "ask" | "approve" | "plan";
export const FAKE_MOCKUP_SCREENS: readonly FakeMockupScreen[] = ["running", "ask", "approve", "plan"];
export const MOCKUP_GOAL =
  "Спроектируй хранение пресетов сессий: что сохраняем, где лежит, как применить к новой папке. Сначала разведка по коду.";

const MOCKUP_DIFF = [
  "--- /dev/null",
  "+++ b/harness/src/harness/presets.py",
  "@@ -0,0 +1,15 @@",
  '+"""Пресеты сессий: манифест и слои."""',
  "+from dataclasses import dataclass",
  "+",
  '+LAYERS = ("conversation", "instructions",',
  '+          "settings", "files", "desktop")',
  "+",
  "+@dataclass(frozen=True)",
  "+class Preset:",
  "+    name: str",
  "+    layers: tuple[str, ...]",
  "+    source_session: str | None",
  "+    at_turn: int | None",
  "+",
  "+def save(name, session, *, layers, at=None):",
  '+    """Секреты — только ссылки env:/!cmd."""',
].join("\n");

/**
 * Deterministic data of the approved mock-ups (`docs/sqwidix-v0.1.4.6/mockups`): two subagents with live
 * feeds, task pill 3/5, a two-question ask card, a write permission with its diff, and a plan.
 * `now` pins elapsed times so screenshots are stable.
 */
export function applyMockup(base: CycleRunSnapshot, screen: FakeMockupScreen, now = Date.now()): CycleRunSnapshot {
  const r: CycleRunSnapshot = { ...base, goal: base.goal || MOCKUP_GOAL, pendingQuestions: [], pendingPermission: null, pendingPlan: null };
  const done = screen !== "running";
  const scout: CycleSubagent = {
    child_id: "root.1", parent: "root", role: "scout", background: false,
    goal: "Найти все места сохранения сессии и чекпоинта", color: "teal", model: "qwen3-coder",
    state: done ? "completed" : "running", startedAt: now - 12_000, ...(done ? { finishedAt: now - 2_000 } : {}),
    ...(done ? { summary: "Найдено 3 механизма: закладка, fork, снимок рабочей папки." } : {}),
    steps: [
      { kind: "search", label: "Искал", detail: "save_bookmark|fork_at_turn|checkpoint", ms: 900 },
      { kind: "read", label: "Прочитал", detail: "session.py:413–470", ms: 300 },
      { kind: "read", label: "Прочитал", detail: "rewind.py:520–600", ms: 280 },
      { kind: "text", label: "Найдено 3 механизма: закладка (тег → id сессии + ход), fork (новая сессия из префикса транскрипта), снимок рабочей папки (git-объекты в .sqwidix/snapshots).", ms: 2_100 },
      { kind: "search", label: "Ищет", detail: "profiles, [profiles.*] в config.py", ms: 400 },
    ],
  };
  const security: CycleSubagent = {
    child_id: "root.2", parent: "root", role: "security", background: false,
    goal: "Какие слои пресета могут унести секреты", color: "violet", model: "qwen3-coder",
    state: done ? "completed" : "running", startedAt: now - 9_000, ...(done ? { finishedAt: now - 1_000 } : {}),
    ...(done ? { summary: "Ключи сохраняются только ссылками env:/!command." } : {}),
    steps: [
      { kind: "thought", label: "Думал", detail: "какие слои содержат значения ключей", ms: 3_000 },
      { kind: "cmd", label: "Выполнил", detail: "rg -n \"api_key|key_file\" harness/src", ms: 600 },
      { kind: "read", label: "Прочитал", detail: "profiles.py", ms: 250 },
    ],
  };
  r.subagents = [scout, security];
  r.tasks = [
    { id: "t1", title: "Разведка: где сохраняется сессия", done: true },
    { id: "t2", title: "Проверка слоёв на секреты", done: true },
    { id: "t3", title: "Формат preset.json", done: true },
    { id: "t4", title: "Модуль presets.py", done: false, active: screen === "approve" },
    { id: "t5", title: "Команда sqwidix presets", done: false },
  ];
  r.steps = [
    { step: 1, action: "think", phase: "completed", note: "4 с" },
    { step: 2, action: "run_command", phase: "completed", note: 'rg -n "save_bookmark"' },
    { step: 3, action: "run_command", phase: "completed", note: 'rg "fork_at_turn"' },
    { step: 4, action: "run_command", phase: "completed", note: "ls ~/.sqwidix" },
    { step: 5, action: "read", phase: "completed", note: "session.py" },
    { step: 6, action: "read", phase: "completed", note: "rewind.py" },
    { step: 7, action: "read", phase: "completed", note: "config.py" },
    { step: 8, action: "read", phase: "completed", note: "profiles.py" },
  ];
  r.step = r.steps.length;
  r.state = "running";
  if (screen === "ask") {
    r.pendingQuestions = [
      {
        question_id: "q-mock-files", text: "Что сохранять из рабочей папки по умолчанию?", why: "Файлы", step: r.step, stage_id: null,
        branch: "main", source: "root", default: "snapshot",
        options: [
          { id: "manifest", label: "Только список и хеши", description: "Лёгкий пресет; при применении покажет, что файлы изменились" },
          { id: "snapshot", label: "Снимок папки по запросу", description: "По умолчанию выключен, включается галочкой при сохранении" },
          { id: "full", label: "Всегда полный снимок", description: "Тяжело и может унести лишнее; не рекомендуется" },
        ],
      },
      {
        question_id: "q-mock-store", text: "Где хранить пресеты?", why: "Хранение", step: r.step, stage_id: null,
        branch: "main", source: "root", default: "local",
        options: [
          { id: "local", label: "Только локально", description: "~/.sqwidix/presets, перенос через export/import" },
          { id: "server", label: "Синхронизировать через сервер", description: "Отдельной версией" },
        ],
      },
    ];
    r.state = "waiting_user";
  } else if (screen === "approve") {
    r.steps = [...r.steps, { step: r.step + 1, action: "write_file", phase: "started", note: "harness/src/harness/presets.py +48" }];
    r.step += 1;
    r.pendingPermission = {
      permission_id: "perm-mock-write", action: "write_file", reason: "Создать presets.py? Запись в рабочей папке.",
      risk: "medium", files: ["harness/src/harness/presets.py"], expires_at: new Date(now + 120_000).toISOString(),
    };
    r.fileChanges = [{ path: "harness/src/harness/presets.py", status: "added", added: 48, removed: 0, unified_diff: MOCKUP_DIFF }];
    r.state = "waiting_permission";
  } else if (screen === "plan") {
    r.pendingPlan = {
      plan_id: "pl-mock", summary: "Модуль session_presets.py, команда sqwidix presets и манифест preset.json v1 со слоями.",
      files_planned: ["harness/src/harness/session_presets.py", "harness/src/harness/cli_presets.py"],
      risks: ["Секреты — только ссылками env:/!command"],
    };
    r.state = "waiting_plan";
  }
  return r;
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
    /** Contract 4 launch (chat-first). */
    launch: CycleLaunch;
    scenario?: FakeScenarioHooks;
  }): CycleRunSnapshot {
    const launch = args.launch;
    const planFirst = launch.phase === "plan";
    const d = {
      goal: launch.text.trim(),
      role: "lead",
      preset: "custom" as const,
      permission: permissionForLaunch(launch),
      network: "denied" as const,
      planBeforeEdit: planFirst,
      usageTracked: false,
    };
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
      goal: d.goal,
      preset: d.preset,
      permission: d.permission,
      network: d.network,
      state: d.planBeforeEdit ? "waiting_plan" : "running",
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
          role: d.role,
          goal: `Analyze: ${d.goal.slice(0, 60)}`,
          background: false,
          state: "running",
          color: "teal",
          steps: [{ kind: "read", label: "Read", detail: "workspace overview", ms: 120 }],
        },
      ],
      pendingPlan: d.planBeforeEdit
        ? {
            plan_id: `pl-${args.cycleId}`,
            summary: `Read-only pre-plan for ${d.preset}: inspect targets and verify tests.`,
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
          source_role: d.role,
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
      usage: { tokens_in: 420, tokens_out: 180, usd: d.usageTracked ? 0.012 : null, tracked: d.usageTracked },
      budgetWarning: sc.emitBudgetWarning ? { pct: 82, limit_kind: "seconds", threshold: 80 } : null,
      rewindPoints: [
        { id: "before_cycle", labelEn: "Before cycle", labelRu: "До цикла", step: 0, kind: "before_cycle" },
        { id: "last_checkpoint", labelEn: "Last checkpoint (step 1)", labelRu: "Последний checkpoint (шаг 1)", step: 1, kind: "last_checkpoint" },
      ],
      modelsUsed: ["fake/local-sim"],
      launch, approval: launch.approval, phase: launch.phase, budget: launch.budget ?? {}, ...(launch.model ? { model: launch.model } : {}),
    };

    if (snapshot.pendingQuestions.length > 0 && !d.planBeforeEdit) {
      snapshot.state = "waiting_user";
    } else if (snapshot.pendingPermission && !d.planBeforeEdit) {
      snapshot.state = "waiting_permission";
    }

    if (sc.mockup) {
      const mocked = applyMockup(snapshot, sc.mockup);
      this.runs.set(args.cycleId, mocked);
      this.notify();
      return { ...mocked };
    }

    if (sc.triggerBudgetFuse) {
      snapshot.state = "stopped";
      snapshot.partial = true;
      snapshot.stopReason = "budget_exceeded";
      clearPendingDecisions(snapshot);
    }

    this.runs.set(args.cycleId, snapshot);
    this.notify();
    return { ...snapshot };
  }

  approvePlan(cycleId: string, decision: "approve" | "revise", note?: string): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    // Owner decision (2026-12-19): Approve leaves plan mode and starts implementation — the plan phase
    // keeps the rights of the chosen access mode, so no launch is refused as "read_only".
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

  updateCycleDiff(cycleId: string, entries: CycleRunSnapshot["cycleDiff"]): void {
    const run = this.runs.get(cycleId);
    if (!run) return;
    run.cycleDiff = entries;
    this.notify();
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

  updateLimits(cycleId: string, extraMinutes: number): CycleRunSnapshot {
    const r = this.runs.get(cycleId);
    if (!r) throw new Error("cycle_not_found");
    r.budgetWarning = null;
    r.step += 1;
    r.steps.push({ step: r.step, action: "limits.update", phase: "completed", note: `+${extraMinutes} min` });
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
    clearPendingDecisions(r);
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
    clearPendingDecisions(r);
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
    clearPendingDecisions(r);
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
