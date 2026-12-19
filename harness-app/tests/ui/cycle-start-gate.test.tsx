// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { StudioProvider } from "../../src/renderer/studio";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import Composer from "../../src/renderer/shell/Composer";

const simulator = vi.hoisted(() => {
  let release!: () => void;
  const ready = new Promise<void>(resolve => { release = resolve; });
  return { ready, release };
});
vi.mock(import("../../src/renderer/cycle/fake-core"), async importOriginal => {
  await simulator.ready;
  return importOriginal();
});

afterEach(() => { cleanup(); localStorage.clear(); });

function Probe() {
  const { runs, followupsFor, simulatorReady } = useCycle();
  return <><div data-testid="runs-count">{runs.length}</div><div data-testid="queued">{followupsFor("sha256:x", "default").items.length}</div><div data-testid="simulator">{String(simulatorReady)}</div></>;
}

const app = () => <LanguageProvider><StudioProvider><CycleProvider initialEngineMode="fake"><Probe /><Composer /></CycleProvider></StudioProvider></LanguageProvider>;

describe("Chat-first start gate (W046-05: Enter or ↑ starts the cycle, the message is the goal)", () => {
  it("starts nothing before Enter, refuses a goal over 20,000 characters, and launches on Enter once the simulator is ready", async () => {
    render(app());
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    expect(screen.getByTestId("runs-count").textContent).toBe("0");
    // There is no Start cycle form any more.
    expect(screen.queryByRole("region", { name: /Cycle launch configuration|Настройка запуска цикла/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Cycle" })).toBeNull();

    fireEvent.change(input, { target: { value: "x".repeat(20_001) } });
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Send" }).disabled).toBe(true);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("runs-count").textContent).toBe("0");

    fireEvent.change(input, { target: { value: "Audit auth guards" } });
    fireEvent.keyDown(input, { key: "Enter" });
    // The simulator is still loading: nothing starts and the draft is kept.
    expect(screen.getByTestId("runs-count").textContent).toBe("0");
    expect(input.value).toBe("Audit auth guards");

    expect(screen.getByTestId("simulator").textContent).toBe("false");
    await act(async () => { simulator.release(); });
    await waitFor(() => expect(screen.getByTestId("simulator").textContent).toBe("true"));
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(screen.getByTestId("runs-count").textContent).toBe("1"));
    await waitFor(() => expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" }).value).toBe(""));
  });

  it("keeps the draft when the launch is refused (a cycle is already active in the folder)", async () => {
    const transport = (await import("../../src/renderer/cycle/fake-core")).FakeCycleTransport;
    const fake = new transport();
    fake.startCycle({ cycleId: "c-1", folderId: "local-preview", folderToken: "sha256:x", folderName: "repo",
      launch: { text: "First", approval: "careful", phase: "build", budget: {}, project: null } });
    render(<LanguageProvider><StudioProvider><CycleProvider initialEngineMode="fake" fakeTransport={fake}><Probe /><Composer /></CycleProvider></StudioProvider></LanguageProvider>);
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    fireEvent.change(input, { target: { value: "Second task" } });
    fireEvent.keyDown(input, { key: "Enter" });
    // While a cycle runs, Enter queues the message (W046-06) instead of starting a second run.
    expect(screen.getByTestId("runs-count").textContent).toBe("1");
    await waitFor(() => expect(screen.getByTestId("queued").textContent).toBe("1"));
    expect(input.value).toBe("");
  });
});
