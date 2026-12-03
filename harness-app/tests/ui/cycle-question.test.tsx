// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider } from "../../src/renderer/cycle/store";
import QuestionCard from "../../src/renderer/cycle/components/QuestionCard";

afterEach(cleanup);

function setupQueue() {
  const transport = new FakeCycleTransport();
  transport.startCycle({
    cycleId: "c-q",
    folderId: "f-q",
    folderToken: "sha256:q",
    folderName: "q-repo",
    draft: {
      goal: "Test question queue",
      preset: "audit",
      role: "critic-general",
      permission: "ask",
      planBeforeEdit: false,
      deadlineKind: "until_stop",
      deadlineMinutes: 60,
      network: "denied",
      usageTracked: false,
      overrideBadge: false,
    },
    scenario: { emitQuestion: true },
  });
  transport.pushQuestion("c-q", {
    question_id: "q-second",
    text: "Confirm follow-up scope?",
    step: 2,
    branch: "main",
    source: "root",
  });
  return transport;
}

describe("QuestionCard FIFO queue", () => {
  it("renders +N more waiting badge, does not auto-submit default, and advances FIFO cleanly", async () => {
    const transport = setupQueue();
    render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <QuestionCard />
        </CycleProvider>
      </LanguageProvider>,
    );

    expect(screen.getByText("Which persistence target should this simulation model?")).toBeTruthy();
    expect(screen.getByTestId("question-queue-badge").textContent).toBe("+1 more waiting");

    // Still waiting until explicit user click/input
    expect(transport.listAll()[0]?.state).toBe("waiting_user");

    fireEvent.click(screen.getByRole("button", { name: /localStorage/ }));
    await waitFor(() => expect(screen.getByText("Confirm follow-up scope?")).toBeTruthy());
    expect(screen.queryByTestId("question-queue-badge")).toBeNull();

    fireEvent.change(screen.getByLabelText("Custom answer"), { target: { value: "Keep scope minimal" } });
    fireEvent.click(screen.getByRole("button", { name: "Send answer" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Owner question" })).toBeNull());
    expect(transport.listAll()[0]?.state).toBe("running");
  });
});
