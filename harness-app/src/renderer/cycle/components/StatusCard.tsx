import { useId, useState } from "react";
import Icon from "../../components/icons";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import { isTerminalCycle } from "../reducer";
import {
  STATE_LABELS_RU,
  deriveDisplayStatus,
  displayStatusDetail,
  displayStatusLabel,
} from "../display-status";
import CycleArtifacts from "./CycleArtifacts";
import type { CycleStage, CycleState } from "../types";

import "./status-card.css";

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

function providerReason(detail: string, language: "en" | "ru"): string {
  const local = (en: string, ru: string) => language === "ru" ? ru : en;
  const code = detail.match(/\bHTTP ([1-5]\d\d)\b/)?.[1];
  const observedStatus = code ? ` (HTTP ${code})` : "";
  const retryAfter = detail.match(/\bRetry-After (\d+(?:\.\d+)?)s\b/)?.[1];
  if (detail.includes("quota_exhausted")) {
    const quota = local("Provider quota exhausted", "Квота провайдера исчерпана") + observedStatus;
    return retryAfter
      ? `${quota}. ${local(`Provider advises waiting ${retryAfter} s`, `Провайдер рекомендует подождать ${retryAfter} с`)}`
      : `${quota}. ${local("Check the provider’s quota", "Проверьте квоту у провайдера")}`;
  }
  if (code === "401" || code === "403" || detail.includes("access_denied")) {
    return local("Model access denied", "Доступ к модели отклонён") + observedStatus
      + local(". Check the API key and model access", ". Проверьте ключ API и доступ к модели");
  }
  if (code === "404" || detail.includes("not_found")) {
    return local("Model endpoint not found", "Маршрут модели не найден") + observedStatus
      + local(". Check the Base URL and Model ID", ". Проверьте базовый URL и ID модели");
  }
  if (/\brate_limits?\b|\brate_limited\b/.test(detail)) {
    return local("Temporary rate limit", "Временное ограничение частоты запросов") + observedStatus;
  }
  if (code === "429" || detail.includes("http_429")) {
    return local("Provider returned HTTP 429. Check its quota and rate limits", "Провайдер вернул HTTP 429. Проверьте квоту и частоту запросов");
  }
  if (code?.startsWith("5") || detail.includes("server_error")) {
    return local("Provider server error", "Ошибка сервера провайдера") + observedStatus;
  }
  if (detail.includes("timeout")) return local("Model request timed out", "Истекло время запроса к модели");
  if (/connection_lost|connection_refused/.test(detail)) {
    return local("Model connection interrupted. Check the network and URL", "Соединение с моделью прервано. Проверьте сеть и URL");
  }
  if (detail.includes("circuit_open")) return local("Primary route paused after retries", "Основной маршрут приостановлен после повторов");
  if (detail.includes("usage_uncertain")) return local("Model usage is unknown", "Расход модели неизвестен");
  return local("Model unavailable", "Модель недоступна");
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
  if (stopReason === "waiting_resources") {
    return language === "ru" ? "Ожидание ресурсов" : "Waiting for resources";
  }
  if (stopReason === "verification_failed") {
    return language === "ru" ? "Проверки не пройдены" : "Verification failed";
  }
  if (stopReason === "model_error" || stopReason === "provider_circuit_open") {
    if (!detail || (detail === "provider_circuit_open" && stopReason === "provider_circuit_open")) {
      return stopReason === "provider_circuit_open"
        ? language === "ru" ? "Ошибка модели после повторов" : "Model error after retries"
        : language === "ru" ? "Ошибка модели" : "Model error";
    }
    const reason = providerReason(detail, language);
    if (!detail.includes("usage_uncertain")) return reason;
    const strict = detail.includes("строгом бюджете") || detail.includes("strict budget");
    if (strict) return `${reason}. ${language === "ru" ? "Строгий бюджет запрещает повтор при неизвестном расходе" : "Strict budget prevents retry when usage is unknown"}`;
    return reason;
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
  return language === "ru" ? STATE_LABELS_RU[state] : state;
}

export default function StatusCard() {
  const { activeCycle, engineMode, stopCycle, updateLimits, relaunchCycle, busy } = useCycle();
  const { language, t } = useI18n();
  const [folded, setFolded] = useState(true);
  const stepsId = useId();

  if (!activeCycle) return null;
  const activeStage = activeCycle.stages.find((s) => s.id === activeCycle.activeStageId) ?? activeCycle.stages.at(-1) ?? null;
  const isTerminal = isTerminalCycle(activeCycle.state);
  const real = engineMode === "real";
  const pendingModel = activeCycle.modelWait;
  const canResume = real && isTerminal && activeCycle.state !== "completed" && activeCycle.isPausedWithCheckpoint;
  // S134-16: the badge shows the presentation status, while data-state keeps the transport truth.
  const displayStatus = deriveDisplayStatus(activeCycle);
  const displayDetail = displayStatusDetail(displayStatus, language);
  const nonOwnerPermissionNotice = displayStatus === "permission_timed_out" || displayStatus === "permission_cancelled";

  return (
    <section
      className="cy-card cy-status-card"
      role="region"
      aria-label={t("Cycle status", "Статус цикла")}
    >
      <header className="cy-card-head">
        <h3>
          {/* R-16: a live cycle shows its state once, in the badge, not as "running running". */}
          {isTerminal
            ? formatTerminalHeadline(
                activeCycle.state,
                activeCycle.partial,
                activeCycle.stopReason,
                language,
                activeCycle.summary ?? activeCycle.errorMessage,
              )
            : t("Cycle", "Цикл")}
        </h3>
        <span
          className="badge"
          data-state={activeCycle.state}
          data-status={displayStatus}
          title={displayDetail ?? undefined}
        >
          {displayStatusLabel(displayStatus, language)}
        </span>
      </header>

      {displayStatus === "user_rejected" && displayDetail && (
        <div className="cy-banner cy-rejection" role="status" data-testid="user-rejected-banner">
          {displayDetail}
        </div>
      )}

      {nonOwnerPermissionNotice && displayDetail && (
        <div
          className="cy-banner cy-warning"
          role="status"
          data-testid={displayStatus === "permission_timed_out" ? "permission-timeout-banner" : "permission-cancelled-banner"}
        >
          {displayDetail}
        </div>
      )}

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

      {pendingModel && (!isTerminal || pendingModel.fallbackTo) && (
        <div className="cy-banner cy-model-wait" role="status" data-testid="model-wait-banner">
          {pendingModel.fallbackTo
            ? t(
                `Switched to fallback model: ${pendingModel.fallbackTo}`,
                `Переключено на резервную модель: ${pendingModel.fallbackTo}`,
              )
            : t(
                `Waiting for model (attempt ${pendingModel.attempt}/${pendingModel.maxAttempts}, ${pendingModel.delayMs}ms)…`,
                `Ожидание модели (попытка ${pendingModel.attempt}/${pendingModel.maxAttempts}, ${pendingModel.delayMs} мс)…`,
              )}
          {" "}{providerReason(pendingModel.reason, language)}{pendingModel.model ? ` (${pendingModel.model})` : ""}.
        </div>
      )}

      {real && isTerminal && activeCycle.state !== "completed" && (
        <p className="cy-summary" role="status" data-testid="checkpoint-status">
          {canResume
            ? t("Checkpoint available. Resume to continue from it.", "Контрольная точка доступна. Возобновите цикл, чтобы продолжить с неё.")
            : t("No checkpoint available for this run.", "У этого цикла нет доступной контрольной точки.")}
        </p>
      )}

      {real && isTerminal && activeCycle.effect === "unknown" && (
        <div className="cy-banner cy-warning" role="alert" data-testid="unknown-effect-banner">
          {t(
            `Outcome of the stopped action is unknown (reason: ${activeCycle.stopReason ?? "unknown"}${
              typeof activeCycle.abortedStep === "number" ? `, step ${activeCycle.abortedStep}` : ""
            }). Inspect the workspace, then decide whether to repeat that action before resuming.`,
            `Исход остановленного действия неизвестен (причина: ${activeCycle.stopReason ?? "неизвестна"}${
              typeof activeCycle.abortedStep === "number" ? `, шаг ${activeCycle.abortedStep}` : ""
            }). Проверьте рабочую папку и подтвердите решение, прежде чем повторять это действие.`,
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
          <button type="button" onClick={() => void updateLimits(activeCycle.cycle, 5)}>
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
          {folded ? <Icon name="right" size={14} /> : <Icon name="chev" size={14} />}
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

      {canResume && <div className="cy-actions"><button type="button" className="cy-primary" disabled={busy} onClick={() => void relaunchCycle(activeCycle.cycle)}>{t("Resume", "Возобновить")}</button></div>}
      {real && isTerminal && <CycleArtifacts key={activeCycle.cycle} run={activeCycle} />}
      {!isTerminal && (
        <div className="cy-actions">
          <button type="button" className="cy-danger" disabled={real && ["starting", "recovering", "stopping"].includes(activeCycle.state)} onClick={() => void stopCycle(activeCycle.cycle, "graceful")}>
            <Icon name="stop" size={12} /> {pendingModel && !pendingModel.fallbackTo ? t("Cancel model wait", "Отменить ожидание модели") : t("Stop", "Стоп")}
          </button>
          <button type="button" disabled={real && ["starting", "recovering"].includes(activeCycle.state)} onClick={() => void stopCycle(activeCycle.cycle, "interrupt")}>
            {t("Interrupt", "Прервать")}
          </button>
        </div>
      )}
    </section>
  );
}
