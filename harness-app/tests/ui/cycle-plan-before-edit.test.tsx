// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { DesktopClient, type DesktopApiLike } from "../../src/renderer/api/client";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { newRealRun, realCycleReducer } from "../../src/renderer/cycle/reducer";
import { CycleProvider, PREVIEW_FOLDER, useCycle, type CycleContextValue } from "../../src/renderer/cycle/store";
import type { CycleRunSnapshot } from "../../src/renderer/cycle/types";
import PlanCard from "../../src/renderer/cycle/components/PlanCard";
import ConversationPane from "../../src/renderer/shell/ConversationPane";
import { waitingForDecision } from "../../src/renderer/shell/feedModel";
import { StudioProvider, useStudio } from "../../src/renderer/studio";

afterEach(() => { cleanup(); window.localStorage.clear(); });
beforeEach(() => { window.localStorage.clear(); });

function makeTransport() {
  const transport = new FakeCycleTransport();
  transport.startCycle({
    cycleId: "c-plan",
    folderId: "f-plan",
    folderToken: "sha256:plan",
    folderName: "plan-repo",
    // «Только план»: a plan launch with the rights of the access mode (owner decision 2026-12-19).
    launch: { text: "Pre-plan gate", approval: "careful", phase: "plan", budget: { seconds: 900 }, project: null },
  });
  return transport;
}

const planCard = () => screen.getByRole("region", { name: "Pre-edit plan review" });

type TerminalOp = "stop" | "complete" | "simulateCrash";
const TERMINAL_OPS: readonly TerminalOp[] = ["stop", "complete", "simulateCrash"];
const EXPECTED_TERMINAL_STATE = { stop: "stopped", complete: "completed", simulateCrash: "crashed" } as const;
type CycleApi = { current: CycleContextValue | null };

function terminate(transport: FakeCycleTransport, cycleId: string, op: TerminalOp): CycleRunSnapshot {
  if (op === "stop") return transport.stop(cycleId, "graceful");
  if (op === "complete") return transport.complete(cycleId);
  return transport.simulateCrash(cycleId);
}

function CycleProbe({ api }: { api: CycleApi }) {
  api.current = useCycle();
  return null;
}

function startTerminalPlanRun(transport: FakeCycleTransport, cycleId: string, folderToken: string) {
  transport.startCycle({
    cycleId,
    folderId: PREVIEW_FOLDER,
    folderToken,
    folderName: "plan-repo",
    launch: { text: "Terminal plan continuity", approval: "careful", phase: "plan", budget: { seconds: 900 }, project: null },
  });
}

function mountConversation(transport: FakeCycleTransport, api: CycleApi) {
  return render(
    <LanguageProvider>
      <StudioProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake" folderId={null}>
          <CycleProbe api={api} />
          <ConversationPane />
        </CycleProvider>
      </StudioProvider>
    </LanguageProvider>,
  );
}

describe("Plan review (approve exits plan mode and starts implementation)", () => {
  it("offers Approve in a plan launch and continues the cycle like a normal build", async () => {
    const transport = makeTransport();
    render(
      <LanguageProvider><CycleProvider fakeTransport={transport} initialEngineMode="fake"><PlanCard /></CycleProvider></LanguageProvider>,
    );
    // The plan is shown; nothing in the folder changes until approval.
    expect(screen.getByTestId("plan-preview").textContent).toContain("Fake simulation preview");
    expect(screen.queryByText(/Approve disabled in read-only mode/)).toBeNull();

    fireEvent.click(within(planCard()).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(transport.listAll()[0]?.state).toBe("running"));
    expect(transport.listAll()[0]?.lastUserDecision).toBeNull();
    await waitFor(() => expect(screen.queryByRole("region", { name: "Pre-edit plan review" })).toBeNull());
  });

  it("sends a revision request with the owner's note as its own answer", async () => {
    const transport = makeTransport();
    render(
      <LanguageProvider><CycleProvider fakeTransport={transport} initialEngineMode="fake"><PlanCard /></CycleProvider></LanguageProvider>,
    );
    const free = screen.getByTestId("decide-free-row").querySelector("input") as HTMLInputElement;
    fireEvent.focus(free);
    fireEvent.change(free, { target: { value: "Cover test_a.py" } });
    fireEvent.click(within(planCard()).getByRole("button", { name: "Revise plan" }));
    await waitFor(() => expect(transport.listAll()[0]?.state).toBe("running"));
    expect(transport.listAll()[0]?.lastUserDecision).toEqual({ kind: "plan_revise", step: 2 });
    expect(transport.listAll()[0]?.steps.at(-1)?.note).toBe("Cover test_a.py");
    // The card says what was sent until a new plan revision arrives.
    expect((await screen.findByTestId("plan-sent")).textContent).toContain("Revision requested");
  });

  it("Dismiss only hides the card and nothing is sent to the engine", async () => {
    const transport = makeTransport();
    render(
      <LanguageProvider><CycleProvider fakeTransport={transport} initialEngineMode="fake"><PlanCard /></CycleProvider></LanguageProvider>,
    );
    fireEvent.click(within(planCard()).getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("region", { name: "Pre-edit plan review" })).toBeNull();
    expect(screen.getByTestId("plan-dismissed").textContent).toContain("Plan dismissed");
    expect(transport.listAll()[0]?.state).toBe("waiting_plan");
    fireEvent.click(screen.getByRole("button", { name: "Back to plan" }));
    expect(planCard()).toBeTruthy();
  });

  it.each(TERMINAL_OPS)("clears pending plan and pending decisions at fake terminal %s", (op) => {
    const transport = makeTransport();
    expect(transport.listAll()[0]?.pendingPlan?.plan_id).toBe("pl-c-plan");
    const terminal = terminate(transport, "c-plan", op);
    expect(terminal.state).toBe(EXPECTED_TERMINAL_STATE[op]);
    expect(terminal.pendingPlan).toBeNull();
    expect(terminal.pendingQuestions).toEqual([]);
    expect(terminal.pendingPermission).toBeNull();
    expect(terminal.lastUserDecision ?? null).toBeNull();
    expect(waitingForDecision(terminal)).toBe(false);
  });

  it.each(TERMINAL_OPS)("frees the Composer endpoint after terminal %s so queue Next completes instead of followup_claim_refused", async (op) => {
    const transport = new FakeCycleTransport();
    const cycleId = `c-plan-${op}`;
    const folderToken = `sha256:terminal-${op}`;
    startTerminalPlanRun(transport, cycleId, folderToken);
    const api: CycleApi = { current: null };
    mountConversation(transport, api);

    // A genuine waiting_plan still takes the composer's place with the plan card.
    await screen.findByRole("region", { name: "Pre-edit plan review" });
    expect(screen.queryByRole("textbox", { name: "Message" })).toBeNull();

    act(() => { terminate(transport, cycleId, op); });
    const input = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    expect(screen.queryByRole("region", { name: "Pre-edit plan review" })).toBeNull();
    expect(transport.listAll()[0]?.pendingPlan).toBeNull();

    act(() => { expect(api.current!.enqueueFollowup(folderToken, "default", "Queued after terminal plan")).toBe(true); });
    fireEvent.click(await screen.findByRole("button", { name: "Next in composer" }));
    await waitFor(() => expect(input.value).toBe("Queued after terminal plan"));
    expect(document.querySelector('[data-error-code="followup_claim_refused"]')).toBeNull();
    expect(api.current!.followupHandoff).toBeNull();
    expect(api.current!.followupsFor(folderToken, "default").items).toEqual([]);
  });

  it("keeps real reducer terminal end clearing pending plan, questions, permission and composer gating unchanged", () => {
    const launch = { text: "Real plan", approval: "careful" as const, phase: "plan" as const, budget: {}, project: null };
    const pendingAll = (cycleId: string) => {
      const started = [newRealRun(cycleId, "f-real", "real-repo", launch)];
      const withPlan = realCycleReducer(started, {
        type: "event",
        cycle: cycleId,
        folderId: "f-real",
        envelope: { v: 1, event: "plan.ready", seq: 1, plan_id: `pl-${cycleId}`, summary: "Real plan", files_planned: ["src/app.ts"], risks: [] },
      });
      const withQuestion = realCycleReducer(withPlan, {
        type: "event",
        cycle: cycleId,
        folderId: "f-real",
        envelope: { v: 1, event: "question", seq: 2, question_id: `q-${cycleId}`, text: "Keep this question", step: 1, branch: "main", source: "root" },
      });
      return realCycleReducer(withQuestion, {
        type: "event",
        cycle: cycleId,
        folderId: "f-real",
        envelope: { v: 1, event: "permission.request", seq: 3, permission_id: `perm-${cycleId}`, action: "write", reason: "Keep this permission", risk: "high", files: ["src/app.ts"], expires_at: "2099-01-01T00:00:00Z" },
      });
    };
    const waiting = pendingAll("c-real-stop-run");
    expect(waiting[0]?.state).toBe("waiting_permission");
    expect(waiting[0]?.pendingPlan?.plan_id).toBe("pl-c-real-stop-run");
    expect(waiting[0]?.pendingQuestions.map((q) => q.question_id)).toEqual(["q-c-real-stop-run"]);
    expect(waiting[0]?.pendingPermission?.permission_id).toBe("perm-c-real-stop-run");
    expect(waitingForDecision(waiting[0])).toBe(true);

    const stopped = realCycleReducer(waiting, {
      type: "event",
      cycle: "c-real-stop-run",
      folderId: "f-real",
      envelope: { v: 1, event: "stopped", seq: 4, reason: "user" },
    });
    expect(stopped[0]?.state).toBe("stopped");
    expect(stopped[0]?.pendingPlan).toBeNull();
    expect(stopped[0]?.pendingQuestions).toEqual([]);
    expect(stopped[0]?.pendingPermission).toBeNull();
    expect(stopped[0]?.lastUserDecision).toBeNull();
    expect(waitingForDecision(stopped[0])).toBe(false);

    const completed = realCycleReducer(pendingAll("c-real-complete-run"), {
      type: "event",
      cycle: "c-real-complete-run",
      folderId: "f-real",
      envelope: { v: 1, event: "finished", seq: 4, partial: false, stop_reason: "finish", exit_code: 0 },
    });
    expect(completed[0]?.state).toBe("completed");
    expect(completed[0]?.pendingPlan).toBeNull();
    expect(completed[0]?.pendingQuestions).toEqual([]);
    expect(completed[0]?.pendingPermission).toBeNull();
    expect(completed[0]?.lastUserDecision).toBeNull();
    expect(waitingForDecision(completed[0])).toBe(false);

    const crashed = realCycleReducer(pendingAll("c-real-crash-run"), {
      type: "event",
      cycle: "c-real-crash-run",
      folderId: "f-real",
      envelope: { v: 1, event: "error", seq: 4, fatal: true, code: "crash", message: "boom" },
    });
    expect(crashed[0]?.state).toBe("crashed");
    expect(crashed[0]?.pendingPlan).toBeNull();
    expect(crashed[0]?.pendingQuestions).toEqual([]);
    expect(crashed[0]?.pendingPermission).toBeNull();
    expect(crashed[0]?.lastUserDecision).toBeNull();
    expect(waitingForDecision(crashed[0])).toBe(false);
  });
});

const REAL_FOLDER = "a3557a15-d28c-40dc-9cef-0920afc35747";
const REAL_TOKEN = "sha256:0123456789abcdef";

const realQuestion = {
  question_id: "q-real-keep",
  text: "Keep this question open",
  step: 1,
  branch: "main",
  source: "root",
};
const realPermission = {
  permission_id: "perm-real-keep",
  action: "write",
  reason: "Keep this permission open",
  risk: "high" as const,
  files: ["src/app.ts"],
  expires_at: "2099-01-01T00:00:00Z",
};
const realPlan = {
  plan_id: "pl-real-keep",
  summary: "Keep this plan open",
  files_planned: ["src/app.ts"],
  risks: [],
};

type StudioApi = { current: ReturnType<typeof useStudio> | null };

type RealTerminal = {
  op: string;
  event: string;
  fields: Record<string, unknown>;
  state: CycleRunSnapshot["state"];
};

const REAL_TERMINALS: readonly RealTerminal[] = [
  { op: "stop", event: "stopped", fields: { reason: "user" }, state: "stopped" },
  { op: "complete", event: "finished", fields: { partial: false, stop_reason: "finish", exit_code: 0 }, state: "completed" },
  { op: "crash", event: "error", fields: { fatal: true, code: "crash", message: "boom" }, state: "crashed" },
];

function StudioProbe({ api }: { api: StudioApi }) {
  api.current = useStudio();
  return null;
}

function realStatusRow(cycle: string, state: CycleRunSnapshot["state"], lastSeq: number, extra: Record<string, unknown> = {}) {
  return { cycle, folderId: REAL_FOLDER, folderToken: REAL_TOKEN, state, last_seq: lastSeq, goal: "Fixture cycle", ...extra };
}

function realFrame(op: string, fields: Record<string, unknown> = {}): RpcResponse {
  return { ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" } };
}

function createRealFixture(initialRows: Record<string, unknown>[]) {
  const requests: RpcRequest[] = [];
  let listener: ((event: BridgeEvent) => void) | undefined;
  const desktop: DesktopApiLike = {
    async rpc(request: RpcRequest): Promise<RpcResponse> {
      requests.push(request);
      if (request.type === "app.info") {
        return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [] } };
      }
      if (request.type === "folder.list") {
        return { ok: true, data: [{ id: REAL_FOLDER, name: "Fixture repo" }] };
      }
      if (request.type === "invoke" && request.op === "cycle.status") {
        return realFrame(request.op, { cycles: initialRows });
      }
      if (request.type === "invoke" && request.op === "cycle.diff") {
        return realFrame(request.op, { cycle: String(request.params?.cycle ?? ""), entries: [] });
      }
      if (request.type === "invoke" && request.op === "cycle.grant") {
        return realFrame(request.op, { folderToken: REAL_TOKEN });
      }
      if (request.type === "stream.start" && request.op === "cycle.start") {
        return { ok: true, data: { streamId: "fixture-stream" } };
      }
      throw new Error(`Unexpected fixture request: ${request.type}${request.type === "invoke" ? `:${request.op}` : ""}`);
    },
    onEvent(callback: (event: BridgeEvent) => void) {
      listener = callback;
      return () => { if (listener === callback) listener = undefined; };
    },
  };
  return {
    desktop,
    client: new DesktopClient(desktop),
    requests,
    dispatch(cycle: string, seq: number, event: string, fields: Record<string, unknown> = {}) {
      act(() => { listener?.({ kind: "cycle", cycle, folderId: REAL_FOLDER, envelope: { v: 1, cycle, event, seq, ...fields } }); });
    },
  };
}

type RealFixture = ReturnType<typeof createRealFixture>;

function mountRealConversation(fixture: RealFixture, api: CycleApi) {
  const studioApi: StudioApi = { current: null };
  const view = render(
    <LanguageProvider>
      <StudioProvider desktop={fixture.desktop}>
        <CycleProvider client={fixture.client} initialEngineMode="real" folderId={REAL_FOLDER}>
          <CycleProbe api={api} />
          <StudioProbe api={studioApi} />
          <ConversationPane />
        </CycleProvider>
      </StudioProvider>
    </LanguageProvider>,
  );
  return { view, studioApi };
}

async function settleRealConversation(api: CycleApi, studioApi: StudioApi) {
  await waitFor(() => {
    expect(api.current?.statusLoading).toBe(false);
    expect(api.current?.activeCycle).not.toBeNull();
    expect(studioApi.current?.folderId).toBe(REAL_FOLDER);
  });
}

function expectReadOnlyRealTraffic(requests: readonly RpcRequest[]) {
  expect(requests.every((request) =>
    request.type === "app.info" ||
    request.type === "folder.list" ||
    (request.type === "invoke" && (request.op === "cycle.status" || request.op === "cycle.diff")),
  )).toBe(true);
}

const WAITING_CASES: readonly (readonly [CycleRunSnapshot["state"], Record<string, unknown>, string])[] = [
  ["waiting_plan", { pending_plan: realPlan }, "Pre-edit plan review"],
  ["waiting_user", { pending_questions: [realQuestion] }, "Owner question"],
  ["waiting_permission", { pending_permission: realPermission }, "Permission request"],
];
const STALE_TERMINALS: readonly CycleRunSnapshot["state"][] = ["stopped", "completed", "crashed"];

describe("Real Provider terminal and pending continuity", () => {
  it.each(WAITING_CASES)("keeps real Provider %s decision-blocking with Composer hidden", async (state, extra, expectedCard) => {
    const fixture = createRealFixture([realStatusRow("cycle-waiting", state, 3, extra)]);
    const api: CycleApi = { current: null };
    const { studioApi } = mountRealConversation(fixture, api);
    await settleRealConversation(api, studioApi);
    expect(api.current?.activeCycle?.state).toBe(state);
    expect(waitingForDecision(api.current?.activeCycle)).toBe(true);
    for (const card of ["Pre-edit plan review", "Owner question", "Permission request"]) {
      if (card === expectedCard) expect(screen.getByRole("region", { name: card })).toBeTruthy();
      else expect(screen.queryByRole("region", { name: card })).toBeNull();
    }
    expect(screen.queryByRole("textbox", { name: "Message" })).toBeNull();
  });

  it.each(REAL_TERMINALS.map((terminal) => [terminal.op, terminal] as const))(
    "clears pending plan, questions and permission through real Provider %s",
    async (_op, terminal) => {
      const cycle = `cycle-terminal-${terminal.op}`;
      const fixture = createRealFixture([realStatusRow(cycle, "running", 1)]);
      const api: CycleApi = { current: null };
      const { studioApi } = mountRealConversation(fixture, api);
      await settleRealConversation(api, studioApi);
      fixture.dispatch(cycle, 2, "plan.ready", {
        plan_id: `pl-${cycle}`, summary: "Real plan", files_planned: ["src/app.ts"], risks: [],
      });
      fixture.dispatch(cycle, 3, "question", {
        question_id: `q-${cycle}`, text: "Keep this question", step: 1, branch: "main", source: "root",
      });
      fixture.dispatch(cycle, 4, "permission.request", {
        permission_id: `perm-${cycle}`, action: "write", reason: "Keep this permission", risk: "high", files: ["src/app.ts"], expires_at: "2099-01-01T00:00:00Z",
      });
      await waitFor(() => {
        const run = api.current?.activeCycle;
        expect(run?.state).toBe("waiting_permission");
        expect(run?.pendingPlan?.plan_id).toBe(`pl-${cycle}`);
        expect(run?.pendingQuestions.map((q) => q.question_id)).toEqual([`q-${cycle}`]);
        expect(run?.pendingPermission?.permission_id).toBe(`perm-${cycle}`);
      });
      expect(screen.queryByRole("textbox", { name: "Message" })).toBeNull();

      fixture.dispatch(cycle, 5, terminal.event, terminal.fields);
      await act(async () => {});
      await waitFor(() => {
        const run = api.current?.activeCycle;
        expect(run?.state).toBe(terminal.state);
        expect(run?.pendingPlan).toBeNull();
        expect(run?.pendingQuestions).toEqual([]);
        expect(run?.pendingPermission).toBeNull();
        expect(run?.lastUserDecision ?? null).toBeNull();
        expect(waitingForDecision(run)).toBe(false);
      });
      expect(await screen.findByRole("textbox", { name: "Message" })).toBeTruthy();
      await waitFor(() => expect(api.current?.activeCycle?.cycleDiff).toEqual([]));
      for (const card of ["Pre-edit plan review", "Owner question", "Permission request"]) {
        expect(screen.queryByRole("region", { name: card })).toBeNull();
      }
      expectReadOnlyRealTraffic(fixture.requests);
    },
  );

  it.each(STALE_TERMINALS)(
    "keeps Composer available for terminal %s even when status carries stale pending data",
    async (state) => {
      const stalePending = {
        pending_plan: { plan_id: "pl-stale", summary: "Stale plan", files_planned: ["src/app.ts"], risks: [] },
        pending_questions: [{ question_id: "q-stale", text: "Stale question", step: 1, branch: "main", source: "root" }],
        pending_permission: { permission_id: "perm-stale", action: "write", reason: "Stale permission", risk: "high", files: ["src/app.ts"], expires_at: "2099-01-01T00:00:00Z" },
      };
      const fixture = createRealFixture([realStatusRow("cycle-stale", state, 9, stalePending)]);
      const api: CycleApi = { current: null };
      const { studioApi } = mountRealConversation(fixture, api);
      await settleRealConversation(api, studioApi);
      await waitFor(() => expect(api.current?.activeCycle?.cycleDiff).toEqual([]));

      const run = api.current?.activeCycle;
      expect(run?.state).toBe(state);
      expect(run?.pendingPlan?.plan_id).toBe("pl-stale");
      expect(run?.pendingQuestions.map((q) => q.question_id)).toEqual(["q-stale"]);
      expect(run?.pendingPermission?.permission_id).toBe("perm-stale");
      expect(waitingForDecision(run)).toBe(false);
      expect(await screen.findByRole("textbox", { name: "Message" })).toBeTruthy();
      for (const card of ["Pre-edit plan review", "Owner question", "Permission request"]) {
        expect(screen.queryByRole("region", { name: card })).toBeNull();
      }
      expectReadOnlyRealTraffic(fixture.requests);
    },
  );

  it.each(REAL_TERMINALS.map((terminal) => [terminal.op, terminal] as const))(
    "preserves authored draft and queue handoff through real Provider after terminal %s",
    async (_op, terminal) => {
      const cycle = `cycle-handoff-${terminal.op}`;
      const fixture = createRealFixture([
        realStatusRow(cycle, "waiting_plan", 1, {
          pending_plan: { plan_id: `pl-${cycle}`, summary: "Plan before terminal", files_planned: ["src/app.ts"], risks: [] },
        }),
      ]);
      const api: CycleApi = { current: null };
      const { studioApi } = mountRealConversation(fixture, api);
      await settleRealConversation(api, studioApi);
      expect(await screen.findByRole("region", { name: "Pre-edit plan review" })).toBeTruthy();
      expect(screen.queryByRole("textbox", { name: "Message" })).toBeNull();

      fixture.dispatch(cycle, 2, terminal.event, terminal.fields);
      await act(async () => {});
      await waitFor(() => expect(api.current?.activeCycle?.state).toBe(terminal.state));
      await waitFor(() => expect(api.current?.activeCycle?.cycleDiff).toEqual([]));
      expect(api.current?.activeCycle?.pendingPlan).toBeNull();
      const input = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
      fireEvent.change(input, { target: { value: "Authored draft" } });
      act(() => { expect(api.current!.enqueueFollowup(REAL_TOKEN, "default", "Queued after terminal plan")).toBe(true); });
      fireEvent.click(await screen.findByRole("button", { name: "Next in composer" }));
      await waitFor(() => expect(input.value).toBe("Authored draft\n\nQueued after terminal plan"));
      expect(document.querySelector('[data-error-code="followup_claim_refused"]')).toBeNull();
      expect(api.current!.followupHandoff).toBeNull();
      expect(api.current!.followupsFor(REAL_TOKEN, "default").items).toEqual([]);
      const runAfter = api.current!.activeCycle;
      expect(runAfter?.state).toBe(terminal.state);
      expect(runAfter?.pendingPlan).toBeNull();
      expect(runAfter?.pendingQuestions).toEqual([]);
      expect(runAfter?.pendingPermission).toBeNull();
      expectReadOnlyRealTraffic(fixture.requests);
    },
  );
});
