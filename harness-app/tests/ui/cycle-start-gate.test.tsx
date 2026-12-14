// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import StartCard from "../../src/renderer/cycle/components/StartCard";

const simulator = vi.hoisted(() => {
  let release!: () => void;
  const ready = new Promise<void>(resolve => { release = resolve; });
  return { ready, release };
});
vi.mock(import("../../src/renderer/cycle/fake-core"), async importOriginal => {
  await simulator.ready;
  return importOriginal();
});

afterEach(cleanup);

function Harness() {
  const { openStartCard, runs, draftOpen } = useCycle();
  return (
    <div>
      <button type="button" onClick={() => openStartCard()}>
        Open cycle
      </button>
      <div data-testid="runs-count">{runs.length}</div>
      <div data-testid="draft-open">{String(draftOpen)}</div>
      <StartCard folderId="f-gate" folderName="gate-repo" />
    </div>
  );
}

describe("Cycle start gate", () => {
  it("never starts a cycle before explicit Start click and enforces 1..20000 char goal", async () => {
    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake">
          <Harness />
        </CycleProvider>
      </LanguageProvider>,
    );

    expect(screen.getByTestId("runs-count").textContent).toBe("0");
    fireEvent.click(screen.getByRole("button", { name: "Open cycle" }));
    expect(screen.getByTestId("runs-count").textContent).toBe("0");

    const startBtn = screen.getByRole("button", { name: "Start" }) as HTMLButtonElement;
    expect(startBtn.disabled).toBe(true);

    const goal = screen.getByLabelText("Goal") as HTMLTextAreaElement;
    fireEvent.change(goal, { target: { value: "x".repeat(20_001) } });
    expect(startBtn.disabled).toBe(true);

    fireEvent.change(goal, { target: { value: "Audit auth guards" } });
    expect(screen.getByRole("status").textContent).toBe("Loading local simulator…");
    expect(startBtn.disabled).toBe(true);
    fireEvent.click(startBtn);
    expect(screen.getByTestId("runs-count").textContent).toBe("0");
    simulator.release();
    await waitFor(() => expect(startBtn.disabled).toBe(false));
    expect(screen.getByTestId("runs-count").textContent).toBe("0");
    fireEvent.click(startBtn);

    await waitFor(() => expect(screen.getByTestId("runs-count").textContent).toBe("1"));
  });

  it("closes StartCard on Cancel without launching anything", () => {
    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake">
          <Harness />
        </CycleProvider>
      </LanguageProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Open cycle" }));
    fireEvent.change(screen.getByLabelText("Goal"), { target: { value: "Refactor" } });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByTestId("draft-open").textContent).toBe("false");
    expect(screen.getByTestId("runs-count").textContent).toBe("0");
  });
});
