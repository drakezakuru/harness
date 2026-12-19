// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
    launch: { text: "Test question queue", approval: "careful", phase: "build", project: null },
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

const card = () => screen.getByRole("region", { name: "Owner question" });

describe("QuestionCard (decision card in the composer area, W046-09)", () => {
  it("pages questions with ‹1/2›, never auto-submits, and confirms the highlighted option", async () => {
    const transport = setupQueue();
    render(
      <LanguageProvider><CycleProvider fakeTransport={transport} initialEngineMode="fake"><QuestionCard /></CycleProvider></LanguageProvider>,
    );

    expect(screen.getByText("Which persistence target should this simulation model?")).toBeTruthy();
    expect(card().textContent).toContain("1/2");
    // Still waiting until an explicit confirmation.
    expect(transport.listAll()[0]?.state).toBe("waiting_user");

    // The engine default is highlighted; Enter confirms it.
    const highlighted = card().querySelector<HTMLElement>('[role="radio"][aria-checked="true"]');
    expect(highlighted?.textContent).toContain("localStorage");
    fireEvent.keyDown(card(), { key: "Enter" });
    await waitFor(() => expect(screen.getByText("Confirm follow-up scope?")).toBeTruthy());
    expect(card().textContent).not.toContain("1/2");

    // A question without options is answered with a custom answer.
    const free = screen.getByLabelText("Custom answer…");
    fireEvent.change(free, { target: { value: "Keep scope minimal" } });
    fireEvent.click(within(card()).getByRole("button", { name: "Send answer" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Owner question" })).toBeNull());
    expect(transport.listAll()[0]?.state).toBe("running");
    expect(transport.listAll()[0]?.steps.at(-1)?.note).toBe("Keep scope minimal");
  });

  it("moves the highlight with arrow keys and numbers, and confirms with Continue", async () => {
    const transport = setupQueue();
    render(
      <LanguageProvider><CycleProvider fakeTransport={transport} initialEngineMode="fake"><QuestionCard /></CycleProvider></LanguageProvider>,
    );
    fireEvent.keyDown(card(), { key: "ArrowDown" });
    expect(card().querySelector('[role="radio"][aria-checked="true"]')?.textContent).toContain("In-memory store");
    fireEvent.keyDown(card(), { key: "1" });
    expect(card().querySelector('[role="radio"][aria-checked="true"]')?.textContent).toContain("localStorage");
    fireEvent.keyDown(card(), { key: "2" });
    fireEvent.click(within(card()).getByRole("button", { name: "Continue" }));
    await waitFor(() => expect(transport.listAll()[0]?.steps.at(-1)?.note).toBe("memory"));
  });
});
