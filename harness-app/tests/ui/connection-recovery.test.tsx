// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { LanguageProvider } from "../../src/renderer/i18n";
import { DesktopClient } from "../../src/renderer/api/client";
import { CycleProvider } from "../../src/renderer/cycle/store";
import CyclePanel from "../../src/renderer/cycle/components/CyclePanel";
import { ConnectionRecoveryNotice } from "../../src/renderer/cycle/components/ConnectionRecoveryNotice";
import { CycleSeqDeduper, connectionPhase, reconnectBackoffMs } from "../../src/renderer/cycle/connection";

beforeEach(() => vi.useFakeTimers());
afterEach(() => { cleanup(); vi.useRealTimers(); localStorage.clear(); });

const failure = (): RpcResponse => ({
  ok: false,
  error: { category: "unavailable", code: "engine_unavailable", message: "The local engine is restarting", exitCode: null },
});
const success = (): RpcResponse => ({ ok: true, data: { ok: true, op: "cycle.status", exitCode: 0, frames: [{ type: "cycle.status", cycles: [] }], text: "" } });

function mockDesktop(status: (call: number) => RpcResponse) {
  let calls = 0;
  const subscriber: { listener?: (event: BridgeEvent) => void } = {};
  return {
    rpc: vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
      if (request.type === "invoke" && request.op === "cycle.status") return status(++calls);
      throw new Error(`unexpected ${request.type}`);
    }),
    onEvent(listener: (event: BridgeEvent) => void) {
      subscriber.listener = listener;
      return () => { subscriber.listener = undefined; };
    },
    statusCalls: () => calls,
  };
}

async function flush(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("S134-21 connection recovery notice", () => {
  it("classifies the timeline: grace, reconnecting, still reconnecting", () => {
    expect(connectionPhase(false, 60_000)).toBe("online");
    expect(connectionPhase(true, 0)).toBe("grace");
    expect(connectionPhase(true, 3_999)).toBe("grace");
    expect(connectionPhase(true, 4_000)).toBe("reconnecting");
    expect(connectionPhase(true, 14_999)).toBe("reconnecting");
    expect(connectionPhase(true, 15_000)).toBe("still_reconnecting");
  });

  it("stays silent during grace, auto-retries once, then offers Retry", async () => {
    const retry = vi.fn();
    const view = render(
      <LanguageProvider>
        <ConnectionRecoveryNotice unavailable onRetry={retry} graceMs={4_000} stillMs={15_000} />
      </LanguageProvider>,
    );
    expect(screen.queryByTestId("connection-recovery-notice")).toBeNull();
    expect(retry).not.toHaveBeenCalled();

    await flush(4_000);
    const notice = screen.getByTestId("connection-recovery-notice");
    expect(notice.getAttribute("data-phase")).toBe("reconnecting");
    expect(notice.textContent).toContain("Reconnecting");
    expect(retry).toHaveBeenCalledTimes(1);

    await flush(11_000);
    expect(screen.getByTestId("connection-recovery-notice").getAttribute("data-phase")).toBe("still_reconnecting");
    expect(screen.getByText("Still reconnecting")).toBeTruthy();
    expect(retry).toHaveBeenCalledTimes(1); // only one automatic retry per episode

    fireEvent.click(screen.getByRole("button", { name: "Retry connection" }));
    expect(retry).toHaveBeenCalledTimes(2);

    view.rerender(
      <LanguageProvider>
        <ConnectionRecoveryNotice unavailable={false} onRetry={retry} graceMs={4_000} stillMs={15_000} />
      </LanguageProvider>,
    );
    expect(screen.queryByTestId("connection-recovery-notice")).toBeNull();
  });

  it("wires status failures to the panel and clears after a successful retry", async () => {
    // 1st status call fails, the automatic retry (2nd) fails too, the manual retry (3rd) succeeds.
    const desktop = mockDesktop((call) => (call <= 2 ? failure() : success()));
    render(
      <LanguageProvider>
        <CycleProvider client={new DesktopClient(desktop)} initialEngineMode="real" folderId={"f-1"}>
          <CyclePanel folderId="f-1" folderName="repo" />
        </CycleProvider>
      </LanguageProvider>,
    );
    await flush();
    expect(desktop.statusCalls()).toBe(1);
    expect(screen.queryByTestId("connection-recovery-notice")).toBeNull(); // grace period

    await flush(4_000);
    expect(desktop.statusCalls()).toBe(2);
    expect(screen.getByTestId("connection-recovery-notice").getAttribute("data-phase")).toBe("reconnecting");
    expect(screen.getByRole("button", { name: "Retry connection" }).hasAttribute("disabled")).toBe(false);

    await flush(11_000);
    expect(screen.getByText("Still reconnecting")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Retry connection" }));
    await flush();
    expect(desktop.statusCalls()).toBe(3);
    expect(screen.queryByTestId("connection-recovery-notice")).toBeNull();
  });

  it("computes bounded exponential backoff and deduplicates replayed cycle seqs (W049-05)", () => {
    expect(reconnectBackoffMs(0)).toBe(1_000);
    expect(reconnectBackoffMs(1)).toBe(2_000);
    expect(reconnectBackoffMs(2)).toBe(4_000);
    expect(reconnectBackoffMs(3)).toBe(8_000);
    expect(reconnectBackoffMs(4)).toBe(15_000);
    expect(reconnectBackoffMs(50)).toBe(15_000);

    const deduper = new CycleSeqDeduper();
    expect(deduper.accept("c-1", 1)).toBe(true);
    expect(deduper.accept("c-1", 1)).toBe(false);
    expect(deduper.accept("c-1", 0)).toBe(false);
    expect(deduper.accept("c-1", 2)).toBe(true);
    expect(deduper.accept("c-2", 1)).toBe(true);
    expect(deduper.accept("c-1", undefined)).toBe(true);
    deduper.reset("c-1");
    expect(deduper.accept("c-1", 1)).toBe(true);
  });

  it("retries with exponential backoff when autoReconnect is enabled (W049-05)", async () => {
    const desktop = mockDesktop((call) => (call <= 2 ? failure() : success()));
    const { unmount } = render(
      <LanguageProvider>
        <CycleProvider client={new DesktopClient(desktop)} initialEngineMode="real" folderId="f-1" autoReconnect>
          <div />
        </CycleProvider>
      </LanguageProvider>,
    );
    await flush();
    expect(desktop.statusCalls()).toBe(1);
    await flush(1_000);
    expect(desktop.statusCalls()).toBe(2);
    await flush(2_000);
    expect(desktop.statusCalls()).toBe(3);
    unmount();
  });
});
