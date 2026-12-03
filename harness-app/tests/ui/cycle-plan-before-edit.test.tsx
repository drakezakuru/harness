// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import PlanCard from "../../src/renderer/cycle/components/PlanCard";

afterEach(cleanup);

function makeTransport(permission: "read_only" | "ask" | "full") {
  const transport = new FakeCycleTransport();
  transport.startCycle({
    cycleId: "c-plan",
    folderId: "f-plan",
    folderToken: "sha256:plan",
    folderName: "plan-repo",
    draft: {
      goal: "Pre-plan gate",
      preset: "refactor",
      role: "lead",
      permission,
      planBeforeEdit: true,
      deadlineKind: "minutes",
      deadlineMinutes: 15,
      network: "denied",
      usageTracked: false,
      overrideBadge: false,
    },
  });
  return transport;
}

describe("Plan-before-edit gate", () => {
  it("disables Approve edits in read_only mode", () => {
    const transport = makeTransport("read_only");
    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <PlanCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    const approve = screen.getByRole("button", { name: "Approve edits" }) as HTMLButtonElement;
    expect(approve.disabled).toBe(true);
    expect(screen.getByText(/Approve disabled in read-only mode/)).toBeTruthy();
  });

  it("allows Steer plan or Approve edits when permitted", async () => {
    const transport = makeTransport("ask");
    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <PlanCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    fireEvent.change(screen.getByLabelText("Revision note"), { target: { value: "Cover test_a.py" } });
    fireEvent.click(screen.getByRole("button", { name: "Steer plan" }));
    await waitFor(() => expect(transport.listAll()[0]?.state).toBe("running"));
  });
});
