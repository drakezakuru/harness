// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { formatTerminalHeadline } from "../../src/renderer/cycle/components/StatusCard";

describe("Cycle terminal truth table", () => {
  it("distinguishes completed clean finish from partial/stopped/aborted/error/budget/time failures in EN and RU", () => {
    expect(formatTerminalHeadline("completed", false, "finish", "en")).toBe("Cycle completed");
    expect(formatTerminalHeadline("completed", false, "finish", "ru")).toBe("Цикл завершён");

    expect(formatTerminalHeadline("stopped", true, "budget_exceeded", "en")).toBe("Budget exceeded");
    expect(formatTerminalHeadline("stopped", true, "seconds_exhausted", "en")).toBe("Time limit reached");
    expect(formatTerminalHeadline("stopped", true, "verification_failed", "en")).toBe("Verification failed");
    expect(formatTerminalHeadline("stopped", true, "waiting_resources", "en")).toBe("Waiting for resources");
    expect(formatTerminalHeadline("stopped", true, "waiting_resources", "ru")).toBe("Ожидание ресурсов");
    expect(formatTerminalHeadline("error", true, "model_error", "en")).toBe("Model error");
    expect(formatTerminalHeadline("error", true, "provider_circuit_open", "ru")).toBe("Ошибка модели после повторов");
    expect(formatTerminalHeadline("crashed", true, undefined, "en")).toMatch(/Crashed/i);
    expect(formatTerminalHeadline("error", true, undefined, "ru")).toMatch(/неполный/i);
    expect(formatTerminalHeadline("stopped", true, "user", "en")).toBe("Stopped");
  });
});
