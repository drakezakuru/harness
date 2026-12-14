// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CycleProvider } from "../../src/renderer/cycle/store";
import StatusCard, { formatTerminalHeadline } from "../../src/renderer/cycle/components/StatusCard";
import { newRealRun, projectCycleEvent } from "../../src/renderer/cycle/reducer";
import type { CycleRunSnapshot } from "../../src/renderer/cycle/types";

afterEach(cleanup);

function makeErrorSnapshot(stopReason: string): CycleRunSnapshot {
  return {
    cycle: "c-failover",
    folderId: "f-fo",
    folderToken: "sha256:fo",
    folderName: "fo-repo",
    goal: "Test provider failover",
    preset: "custom",
    permission: "ask",
    network: "denied",
    state: "error",
    partial: true,
    aborted: false,
    stopReason,
    step: 3,
    lastSeq: 5,
    stages: [],
    activeStageId: null,
    steps: [{ step: 3, action: "model.call", phase: "failed", note: stopReason }],
    subagents: [],
    pendingPlan: null,
    pendingQuestions: [],
    pendingPermission: null,
    findings: [],
    evidence: [],
    notChecked: ["integration"],
    usage: { tokens_in: 120, tokens_out: 0, usd: null, tracked: false },
    budgetWarning: null,
    rewindPoints: [],
    modelsUsed: ["primary/m1", "fallback/m2"],
  };
}

describe("Provider failover & circuit breaker surface", () => {
  it("reports provider_circuit_open and model_error cleanly without masking as success", async () => {
    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake" initialRuns={[makeErrorSnapshot("provider_circuit_open")]}>
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect((await screen.findByRole("heading", { level: 3, name: "Model error after retries" })).textContent).toBe("Model error after retries");
    expect(screen.getByText("error")).toBeTruthy();
  });


  it.each([
    ["access_denied, HTTP 403", "Model access denied (HTTP 403)", "Доступ к модели отклонён (HTTP 403)"],
    ["rate_limited, HTTP 429", "Temporary rate limit (HTTP 429)", "Временное ограничение частоты запросов (HTTP 429)"],
    ["quota_exhausted, HTTP 429, Retry-After 60s", "Provider advises waiting 60 s", "Провайдер рекомендует подождать 60 с"],
    ["server_error, HTTP 502", "Provider server error (HTTP 502)", "Ошибка сервера провайдера (HTTP 502)"],
    ["timeout, usage_uncertain — повтор запрещён при строгом бюджете", "Model request timed out. Strict budget", "Истекло время запроса к модели. Строгий бюджет"],
    ["connection_lost", "Model connection interrupted", "Соединение с моделью прервано"],
    ["usage_uncertain", "Model usage is unknown", "Расход модели неизвестен"],
  ])("describes %s in both locales", (detail, en, ru) => {
    expect(formatTerminalHeadline("error", true, "model_error", "en", detail)).toContain(en);
    expect(formatTerminalHeadline("error", true, "model_error", "ru", detail)).toContain(ru);
  });

  it("renders waiting_model banner on provider.retry/fallback, summary/limitations on finished, and honest 401/503 headlines", async () => {
    let snap = newRealRun("c-retry", "f-1", "repo");
    snap = projectCycleEvent(snap, {
      v: 1, event: "provider.retry", seq: 1, attempt: 1, max_attempts: 3, delay_ms: 500, reason: "rate_limit", model: "m1",
    });
    expect(snap.modelWait?.attempt).toBe(1);
    const { rerender } = render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake" initialRuns={[snap]}>
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect((await screen.findByTestId("model-wait-banner")).textContent).toContain("Waiting for model (attempt 1/3, 500ms)");

    snap = projectCycleEvent(snap, {
      v: 1, event: "provider.fallback", seq: 2, from_model: "m1", to_model: "m2", reason: "primary_unavailable", owner_approved: true,
    });
    rerender(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake" initialRuns={[snap]}>
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    await waitFor(() => expect(screen.getByTestId("model-wait-banner").textContent).toContain("Switched to fallback model: m2"));

    const err503 = projectCycleEvent(snap, {
      v: 1, event: "finished", seq: 3, stop_reason: "model_error", partial: true, exit_code: 1,
      summary: "модель не ответила: HTTP 503; usage_uncertain — повтор запрещён при строгом бюджете",
      limitations: ["usage_uncertain"],
    });
    rerender(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake" initialRuns={[err503]}>
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    await waitFor(() => expect(screen.getByRole("heading", { level: 3 }).textContent).toContain("503"));
    expect(screen.getByTestId("cycle-summary").textContent).toContain("usage_uncertain");
    expect(screen.getByTestId("cycle-limitations").textContent).toContain("usage_uncertain");

    const err401 = projectCycleEvent(newRealRun("c-401", "f-1", "repo"), {
      v: 1, event: "finished", seq: 1, stop_reason: "model_error", partial: true, exit_code: 1,
      summary: "модель не ответила: HTTP 401",
    });
    rerender(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake" initialRuns={[err401]}>
          <StatusCard />
        </CycleProvider>
      </LanguageProvider>,
    );
    await waitFor(() => expect(screen.getByRole("heading", { level: 3 }).textContent).toContain("HTTP 401"));
  });
});
