// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { newRealRun, realCycleReducer } from "../../src/renderer/cycle/reducer";
import { CycleProvider, PREVIEW_FOLDER, useCycle, type CycleContextValue } from "../../src/renderer/cycle/store";
import type { CycleRunSnapshot } from "../../src/renderer/cycle/types";
import PlanCard from "../../src/renderer/cycle/components/PlanCard";
import ConversationPane from "../../src/renderer/shell/ConversationPane";
import { waitingForDecision } from "../../src/renderer/shell/feedModel";
import { StudioProvider } from "../../src/renderer/studio";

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

  it("keeps real reducer terminal end clearing pending plan and composer gating unchanged", () => {
    const launch = { text: "Real plan", approval: "careful" as const, phase: "plan" as const, budget: {}, project: null };
    const planReady = (cycleId: string) => realCycleReducer([newRealRun(cycleId, "f-real", "real-repo", launch)], {
      type: "event",
      cycle: cycleId,
      folderId: "f-real",
      envelope: { v: 1, event: "plan.ready", seq: 1, plan_id: `pl-${cycleId}`, summary: "Real plan", files_planned: ["src/app.ts"], risks: [] },
    });
    const waiting = planReady("c-real-stop-run");
    expect(waiting[0]?.state).toBe("waiting_plan");
    expect(waiting[0]?.pendingPlan?.plan_id).toBe("pl-c-real-stop-run");
    expect(waitingForDecision(waiting[0])).toBe(true);

    const stopped = realCycleReducer(waiting, {
      type: "event",
      cycle: "c-real-stop-run",
      folderId: "f-real",
      envelope: { v: 1, event: "stopped", seq: 2, reason: "user" },
    });
    expect(stopped[0]?.state).toBe("stopped");
    expect(stopped[0]?.pendingPlan).toBeNull();
    expect(stopped[0]?.pendingQuestions).toEqual([]);
    expect(stopped[0]?.pendingPermission).toBeNull();
    expect(stopped[0]?.lastUserDecision).toBeNull();
    expect(waitingForDecision(stopped[0])).toBe(false);

    const completed = realCycleReducer(planReady("c-real-complete-run"), {
      type: "event",
      cycle: "c-real-complete-run",
      folderId: "f-real",
      envelope: { v: 1, event: "finished", seq: 2, partial: false, stop_reason: "finish", exit_code: 0 },
    });
    expect(completed[0]?.state).toBe("completed");
    expect(completed[0]?.pendingPlan).toBeNull();
    expect(waitingForDecision(completed[0])).toBe(false);

    const crashed = realCycleReducer(planReady("c-real-crash-run"), {
      type: "event",
      cycle: "c-real-crash-run",
      folderId: "f-real",
      envelope: { v: 1, event: "error", seq: 2, fatal: true, code: "crash", message: "boom" },
    });
    expect(crashed[0]?.state).toBe("crashed");
    expect(crashed[0]?.pendingPlan).toBeNull();
    expect(waitingForDecision(crashed[0])).toBe(false);
  });
});
