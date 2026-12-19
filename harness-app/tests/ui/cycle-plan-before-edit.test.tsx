// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import PlanCard from "../../src/renderer/cycle/components/PlanCard";

afterEach(cleanup);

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
});
