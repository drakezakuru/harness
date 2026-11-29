// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "../../src/renderer/App";
import { sanitizeCardHtml } from "../../src/renderer/components/InteractiveReplyCard";
import type { BridgeEvent, InvokeResult, RpcRequest, RpcResponse } from "../../src/shared/ipc";

afterEach(cleanup);

function invoked(frames: InvokeResult["frames"] = []): InvokeResult {
  return { ok: true, op: "x", exitCode: 0, frames, text: "", stderrTail: "" };
}

function makeDesktop() {
  const listeners = new Set<(event: BridgeEvent) => void>();
  const calls: RpcRequest[] = [];
  const api = {
    calls,
    rpc: vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
      calls.push(request);
      if (request.type === "app.info") {
        return { ok: true, data: { version: "0.1.0", platform: "test", profile: "configured", cli: "harness", operations: [] } };
      }
      if (request.type === "folder.list") {
        return { ok: true, data: [{ id: "00000000-0000-4000-8000-0000000000f1", name: "Проект" }] };
      }
      if (request.type === "flow.start") return { ok: true, data: { flowId: "flow-1" } };
      if (request.type === "invoke") {
        if (request.op === "parity.catalog") return { ok: true, data: invoked([{ type: "parity.catalog", version: 1, actions: [] }]) };
        return { ok: true, data: invoked([]) };
      }
      return { ok: true, data: {} };
    }),
    onEvent: (listener: (event: BridgeEvent) => void) => {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
  };
  const emit = (event: BridgeEvent) => {
    act(() => {
      for (const listener of listeners) listener(event);
    });
  };
  return { ...api, emit };
}

describe("Desktop UI/UX (Wave 3.1)", () => {
  it("switches Agent | IDE mode and toggles light/dark theme", () => {
    const desktop = makeDesktop();
    render(<App desktop={desktop} />);

    const agentBtn = screen.getByRole("button", { name: "Agent" });
    const ideBtn = screen.getByRole("button", { name: "IDE" });
    expect(agentBtn.getAttribute("aria-pressed")).toBe("true");
    expect(ideBtn.getAttribute("aria-pressed")).toBe("false");

    fireEvent.click(ideBtn);
    expect(ideBtn.getAttribute("aria-pressed")).toBe("true");

    const themeBtn = screen.getByRole("button", { name: "Переключить тему" });
    fireEvent.click(themeBtn);
    expect(document.documentElement.dataset.theme).toBe("light");
    fireEvent.click(themeBtn);
    expect(document.documentElement.dataset.theme).toBe("dark");
  });

  it("renders swarm_narrator status, collapsible step cards, and sanitized InteractiveReplyCard", async () => {
    const desktop = makeDesktop();
    render(<App desktop={desktop} />);

    desktop.emit({
      kind: "frame",
      streamId: "s1",
      op: "task.follow",
      frame: { type: "swarm.view", running_summary: "worker-1 active on #5", agent: "narrator" },
    });
    expect(screen.getByLabelText("статус роя").textContent).toContain("worker-1 active on #5");
    expect(screen.getByLabelText("режим разрешений").textContent).toContain("smart");

    desktop.emit({
      kind: "frame",
      streamId: "s1",
      op: "task.follow",
      frame: {
        kind: "interactive_card",
        title: "Test Summary",
        summary: "All green",
        metrics: { Passed: 33 },
        actions: [{ id: "next", label: "Next step", payload: "run build" }],
        html: "<p>Safe</p><script>alert(1)</script><img src=x onerror=alert(2)>",
      },
    });

    expect(await screen.findByLabelText("Карточка: Test Summary")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Next step" }));
    expect(desktop.calls.some((c) => c.type === "flow.start" && c.flow === "run")).toBe(true);

    const cleaned = sanitizeCardHtml("<p>ok</p><script>evil()</script><div onclick=hack()>hi</div>");
    expect(cleaned).not.toContain("<script");
    expect(cleaned).not.toContain("onclick=");
  });
});
