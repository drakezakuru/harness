import { isTerminalCycle } from "./reducer";
import type { CycleRunSnapshot, CycleState } from "./types";

/**
 * S134-16: presentation-level status map.
 *
 * Transport states (`CycleState`) stay exactly as the sidecar reports them; this
 * module only derives the extra statuses the UI shows on top of existing events:
 *   rate_limited                <- provider.retry with a rate-limit/quota reason
 *   awaiting_user_confirmation  <- waiting_permission | waiting_plan
 *   user_rejected               <- permission.resolved(deny, by:owner/absent) | plan.approved(revise)
 *   permission_timed_out        <- permission.resolved(deny, by:timeout)
 *   permission_cancelled        <- permission.resolved(deny, by:disconnect|stop|non-owner)
 *
 * No protocol field is added: every input already exists in the envelope stream.
 */
export type CycleDisplayStatus = CycleState | "rate_limited" | "awaiting_user_confirmation" | "user_rejected"
  | "permission_timed_out" | "permission_cancelled";

export const STATE_LABELS_RU: Record<CycleState, string> = {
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

const DISPLAY_LABELS: Record<Exclude<CycleDisplayStatus, CycleState>, { en: string; ru: string }> = {
  rate_limited: { en: "Rate limited", ru: "Ограничение частоты" },
  awaiting_user_confirmation: { en: "Awaiting your confirmation", ru: "Ждёт вашего подтверждения" },
  user_rejected: { en: "Rejected by you", ru: "Отклонено вами" },
  permission_timed_out: { en: "Permission request timed out", ru: "Запрос разрешения истёк" },
  permission_cancelled: { en: "Permission request cancelled", ru: "Запрос разрешения отменён" },
};

/** Provider retry reasons that mean "slow down", not "the model is down". */
export function isRateLimitedReason(detail: string): boolean {
  return /\brate_limits?\b|\brate_limited\b|\bhttp_429\b|\bquota_exhausted\b|\bHTTP 429\b/i.test(detail);
}

export function deriveDisplayStatus(
  run: Pick<CycleRunSnapshot, "state" | "modelWait" | "lastUserDecision" | "lastPermissionOutcome">,
): CycleDisplayStatus {
  // Terminal truth is never re-labelled by a transient provider notice.
  if (isTerminalCycle(run.state)) return run.state;
  if (run.state === "waiting_permission" || run.state === "waiting_plan") return "awaiting_user_confirmation";
  if (run.modelWait && !run.modelWait.fallbackTo && isRateLimitedReason(run.modelWait.reason)) return "rate_limited";
  if (run.state === "running" && run.lastPermissionOutcome) return run.lastPermissionOutcome.kind;
  if (run.state === "running" && run.lastUserDecision) return "user_rejected";
  return run.state;
}

export function displayStatusLabel(status: CycleDisplayStatus, language: "en" | "ru"): string {
  if (status in DISPLAY_LABELS) {
    const label = DISPLAY_LABELS[status as keyof typeof DISPLAY_LABELS];
    return language === "ru" ? label.ru : label.en;
  }
  const state = status as CycleState;
  return language === "ru" ? STATE_LABELS_RU[state] : state;
}

/** Extra explanation for statuses whose name alone could be misread. */
export function displayStatusDetail(status: CycleDisplayStatus, language: "en" | "ru"): string | null {
  if (status === "user_rejected") {
    return language === "ru"
      ? "Вы отклонили запрос агента. Цикл продолжился без него."
      : "You rejected the agent's request. The cycle continued without it.";
  }
  if (status === "permission_timed_out") {
    return language === "ru"
      ? "Запрос разрешения истёк и был отклонён автоматически. Это не ваш отказ."
      : "The permission request expired and was denied automatically. This was not your rejection.";
  }
  if (status === "permission_cancelled") {
    return language === "ru"
      ? "Запрос разрешения отменён без решения владельца и отклонён по fail-closed. Это не ваш отказ."
      : "The permission request was cancelled without an owner decision and denied fail-closed. This was not your rejection.";
  }
  if (status === "rate_limited") {
    return language === "ru"
      ? "Провайдер попросил снизить частоту запросов. Цикл ждёт и повторит обращение."
      : "The provider asked us to slow down. The cycle is waiting and will retry.";
  }
  return null;
}
