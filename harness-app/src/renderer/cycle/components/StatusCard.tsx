import { useId, useState } from "react";
import { ChevronDown, ChevronRight, Square } from "lucide-react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import { isTerminalCycle } from "../reducer";
import CycleArtifacts from "./CycleArtifacts";
import type { CycleStage, CycleState } from "../types";

import "./status-card.css";

const stateLabelsRu: Record<CycleState, string> = {
  idle: "Готов к запуску",
  starting: "Запуск",
  running: "Выполняется",
  waiting_plan: "Ожидает плана",
  waiting_user: "Ожидает ответа",
  waiting_permission: "Ожидает разрешения",
  waiting_children: "Ожидает субагентов",
  waiting_review: "Ожидает проверки",
  stopping: "Останавливается",
  stopped: "Остановлен",
  completed: "Завершён",
  error: "Ошибка",
  crashed: "Связь потеряна",
  recovering: "Восстанавливается",
};

const detailsRu: Record<string, string> = {
  pending: "ожидает", running: "выполняется", done: "пройден", failed: "ошибка",
  partial: "частично", aborted: "прерван", skipped: "пропущен", stopped: "остановлен",
  pass: "пройдена", real_fail: "не пройдена", timeout: "истекло время", infra: "сбой среды",
  flaky: "нестабильна", started: "начат", completed: "завершён",
  tokens: "токены", usd: "доллары", seconds: "секунды", steps: "шаги",
};

function detailLabel(value: string, language: "en" | "ru"): string {
  return language === "ru" ? detailsRu[value] ?? value : value;
}

export function formatStageLabel(stage: CycleStage, language: "en" | "ru"): string {
  const base = language === "ru" ? `Этап ${stage.index}` : `Stage ${stage.index}`;
  const withTotal = stage.total !== null ? `${base}/${stage.total}` : base;
  const statusLabel = language === "ru" ? detailLabel(stage.status, language) : stage.status === "done" ? "passed" : stage.status;
  return `${withTotal}: ${stage.title} (${statusLabel})`;
}

export function formatTerminalHeadline(
  state: CycleState,
  partial: boolean,
  stopReason: string | undefined,
  language: "en" | "ru",
  detail?: string | null,
): string {
  if (state === "completed" && !partial && stopReason === "finish") {
    return language === "ru" ? "Цикл завершён" : "Cycle completed";
  }
  if (stopReason === "budget_exceeded") {
    return language === "ru" ? "Бюджет исчерпан" : "Budget exceeded";
  }
  if (stopReason === "seconds_exhausted") {
    return language === "ru" ? "Лимит времени исчерпан" : "Time limit reached";
  }
  if (stopReason === "verification_failed") {
    return language === "ru" ? "Проверки не пройдены" : "Verification failed";
  }
  if (stopReason === "provider_circuit_open") {
    return language === "ru" ? "Ошибка модели после повторов" : "Model error after retries";
  }
  if (stopReason === "model_error") {
    const text = detail ?? "";
    if (text.includes("503") || text.includes("usage_uncertain")) {
      return language === "ru"
        ? "Модель вернула 503 (расход неизвестен — повтор запрещён бюджетом)"
        : "Model returned 503 (usage uncertain — retry disabled by strict budget)";
    }
    if (text.includes("HTTP 401") || text.includes("HTTP 403")) {
      return language === "ru"
        ? "Ошибка доступа к модели (401/403 — без повторов)"
        : "Model access error (401/403 — no retries)";
    }
    return language === "ru" ? "Ошибка модели" : "Model error";
  }
  if (state === "crashed") {
    return language === "ru" ? "Связь потеряна" : "Crashed — checkpoint recovery";
  }
  if (state === "error") {
    return language === "ru" ? "Ошибка выполнения; итог неполный" : "Execution error (partial)";
  }
  if (state === "stopped") {
    return language === "ru" ? "Остановлено" : "Stopped";
  }
  return language === "ru" ? stateLabelsRu[state] : state;
}

export default function StatusCard() {
  const { activeCycle, engineMode, stopCycle, updateLimits, resumeCycle, busy, draftOpen } = useCycle();
  const { language, t } = useI18n();
  const [folded, setFolded] = useState(true);
  const stepsId = useId();

  if (!activeCycle) return null;
  const activeStage = activeCycle.stages.find((s) => s.id === activeCycle.activeStageId) ?? activeCycle.stages.at(-1) ?? null;
  const isTerminal = isTerminalCycle(activeCycle.state);
  const real = engineMode === "real";
  const canResume = real && isTerminal && activeCycle.state !== "completed" && activeCycle.isPausedWithCheckpoint;

  return (
    <section
      className="cy-card cy-status-card"
      role="region"
      aria-label={t("Cycle status", "Статус цикла")}
    >
      <header className="cy-card-head">
        <h3>
          {formatTerminalHeadline(
            activeCycle.state,
            activeCycle.partial,
            activeCycle.stopReason,
            language,
            activeCycle.summary ?? activeCycle.errorMessage,
          )}
        </h3>
        <span className="badge" data-state={activeCycle.state}>
          {language === "ru" ? stateLabelsRu[activeCycle.state] : activeCycle.state}
        </span>
      </header>

      {activeCycle.errorMessage && <p className="cy-warning" role="alert">{activeCycle.errorMessage}</p>}

      {activeCycle.summary && (
        <p className="cy-summary" data-testid="cycle-summary">
          {activeCycle.summary}
        </p>
      )}

      {activeCycle.limitations && activeCycle.limitations.length > 0 && (
        <ul className="cy-limitations" data-testid="cycle-limitations">
          {activeCycle.limitations.map((item, idx) => (
            <li key={idx}>{item}</li>
          ))}
        </ul>
      )}

      {activeCycle.modelWait && (!isTerminal || activeCycle.modelWait.fallbackTo) && (
        <div className="cy-banner cy-model-wait" role="status" data-testid="model-wait-banner">
          {activeCycle.modelWait.fallbackTo
            ? t(
                `Switched to fallback model: ${activeCycle.modelWait.fallbackTo}`,
                `Переключено на резервную модель: ${activeCycle.modelWait.fallbackTo}`,
              )
            : t(
                `Waiting for model (attempt ${activeCycle.modelWait.attempt}/${activeCycle.modelWait.maxAttempts}, ${activeCycle.modelWait.delayMs}ms)…`,
                `Ожидание модели (попытка ${activeCycle.modelWait.attempt}/${activeCycle.modelWait.maxAttempts}, ${activeCycle.modelWait.delayMs}мс)…`,
              )}
        </div>
      )}

      {activeCycle.recoveredWarning && (
        <div className="cy-banner cy-recovery" role="status" data-testid="recovery-banner">
          {activeCycle.recoveredWarning}
        </div>
      )}

      {activeCycle.budgetWarning && !isTerminal && (
        <div className="cy-banner cy-budget-warning" role="status" data-testid="budget-warning-banner">
          <span>
            {t(
              `Budget reached ${activeCycle.budgetWarning.pct}% (${activeCycle.budgetWarning.limit_kind}).`,
              `Бюджет достиг ${activeCycle.budgetWarning.pct}% (${detailLabel(activeCycle.budgetWarning.limit_kind, language)}).`,
            )}
          </span>
          <button type="button" onClick={() => void updateLimits(activeCycle.cycle, 50_000)}>
            {t("Raise limit", "Изменить лимит")}
          </button>
          <button type="button" onClick={() => void stopCycle(activeCycle.cycle, "graceful")}>
            {t("Stop", "Стоп")}
          </button>
        </div>
      )}

      <div className="cy-meta">
        <span>
          {t("Step", "Шаг")}: {activeCycle.step}
        </span>
        {activeStage && (
          <span data-testid="cycle-stage-label">{formatStageLabel(activeStage, language)}</span>
        )}
        <span data-testid="usage-summary">
          {engineMode === "fake" ? t("Fake · ", "Демо · ") : ""}
          {activeCycle.usage.tokens_in + activeCycle.usage.tokens_out} {t("tok", "токенов")} ({t("in", "вход")} {activeCycle.usage.tokens_in} / {t("out", "выход")} {activeCycle.usage.tokens_out}) ·{" "}
          {activeCycle.usage.tracked && activeCycle.usage.usd !== null
            ? `$${activeCycle.usage.usd.toFixed(3)} (${t("estimated", "оценка")})`
            : t("Not tracked", "Расход не отслеживается")} · {t("cache hit: n/a", "Попадания в кэш: нет данных")}
        </span>
        {activeCycle.modelsUsed.length > 0 && (
          <span data-testid="models-used">
            {t("Models", "Модели")}: {activeCycle.modelsUsed.join(", ")}
          </span>
        )}
      </div>

      {activeCycle.evidence.length > 0 && (
        <div className="cy-evidence" aria-label={t("Verification evidence", "Результаты проверок")}>
          {activeCycle.evidence.map((ev) => (
            <span key={ev.check_id} className="badge" data-chip={ev.status}>
              {ev.check_id}: {detailLabel(ev.status, language)}
            </span>
          ))}
        </div>
      )}

      {activeCycle.subagents.length > 0 && (
        <div className="cy-subagents" role="list" aria-label={t("Subagents", "Субагенты")}>
          {activeCycle.subagents.map((sa) => (
            <div key={sa.child_id} className="cy-subagent-row" role="listitem">
              <div>
                <strong>{sa.role}</strong> ({sa.child_id})
                {sa.state !== "running" && <span className="badge" data-chip={sa.state}>{detailLabel(sa.state, language)}</span>}
                {sa.background && <span className="badge">{t("bg", "фон")}</span>}
              </div>
              <small>
                {sa.state === "running" ? t("Running", "Работает") : t("Ended", "Завершён")} · {sa.goal}
                {sa.summary ? ` — ${sa.summary}` : ""}
              </small>
            </div>
          ))}
        </div>
      )}

      <div className="cy-folding">
        <button
          type="button"
          aria-expanded={!folded}
          aria-controls={stepsId}
          onClick={() => setFolded((v) => !v)}
        >
          {folded ? <ChevronRight size={14} aria-hidden="true" /> : <ChevronDown size={14} aria-hidden="true" />}
          {t(`Turn process (${activeCycle.steps.length})`, `Шаги хода (${activeCycle.steps.length})`)}
        </button>
        <ul id={stepsId} role="list" hidden={folded}>
          {activeCycle.steps.map((st, idx) => (
            <li key={`${st.step}-${idx}`}>
              #{st.step} {st.action} ({detailLabel(st.phase, language)}){st.note ? ` — ${st.note}` : ""}
            </li>
          ))}
        </ul>
      </div>

      {canResume && <div className="cy-actions"><button type="button" disabled={busy || draftOpen} onClick={() => resumeCycle(activeCycle.cycle)}>{t("Resume", "Возобновить")}</button></div>}
      {real && isTerminal && <CycleArtifacts key={activeCycle.cycle} run={activeCycle} />}
      {!isTerminal && (
        <div className="cy-actions">
          <button type="button" disabled={real && ["starting", "recovering", "stopping"].includes(activeCycle.state)} onClick={() => void stopCycle(activeCycle.cycle, "graceful")}>
            <Square size={12} aria-hidden="true" /> {t("Stop", "Стоп")}
          </button>
          <button type="button" disabled={real && ["starting", "recovering"].includes(activeCycle.state)} onClick={() => void stopCycle(activeCycle.cycle, "interrupt")}>
            {t("Interrupt", "Прервать")}
          </button>
        </div>
      )}
    </section>
  );
}
