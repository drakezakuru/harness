import { useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { ChevronDown, ListChecks } from "lucide-react";
import { useI18n, type Language } from "../i18n";
import { isValidShiftObjective, MAX_OBJECTIVE_LENGTH, PASS_INTERVAL_MS, type Observation, type QualityShift } from "./shift";
import { markQualityShiftLifecycle, markQualityShiftRenderEntry, useQualityShift } from "./useQualityShift";
import { useBeforeLeave } from "../studio/useBeforeLeave";
import "./shift-panel.css";

type Translate = ReturnType<typeof useI18n>["t"];
type Controller = ReturnType<typeof useQualityShift>;
const checks = ["language", "labels", "layout"] as const;
const timeOptions = { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" } as const;
const clock = { en: new Intl.DateTimeFormat("en", timeOptions), ru: new Intl.DateTimeFormat("ru", timeOptions) };
function Time({ at, language }: { at: number; language: Language }) {
  return <time dateTime={new Date(at).toISOString()}>{clock[language].format(at)}</time>;
}
function checkName(id: Observation["id"], t: Translate) {
  return id === "language" ? t("Page language", "Язык страницы") : id === "labels" ? t("Button names", "Названия кнопок") : t("Page width", "Ширина страницы");
}
function verdict(status: Observation["status"], t: Translate) {
  return status === "pass" ? t("Passed", "Пройдено") : status === "fail" ? t("Failed", "Не пройдено") : t("Skipped", "Пропущено");
}
function evidence({ id, detail }: Observation, t: Translate) {
  if (detail === "studio-unavailable") return t("No active Studio view to inspect.", "Нет активной области Studio для проверки.");
  if (id === "language") {
    if (detail === "en" || detail === "ru") return t(`Document language: ${detail}.`, `Язык документа: ${detail}.`);
    if (detail === "missing") return t("No document language set.", "Язык документа не задан.");
    if (detail === "unsupported") return t("Expected en or ru.", "Ожидался en или ru.");
  } else if (id === "labels") {
    if (detail === "modal-active") return t("A dialog is open. Studio buttons were not checked.", "Открыто диалоговое окно. Кнопки Studio не проверялись.");
    if (detail === "no-buttons") return t("No visible, enabled buttons to measure.", "Нет видимых доступных кнопок для проверки.");
    const match = /^named:(\d{1,3})\/(\d{1,3})(:limited)?$/.exec(detail);
    if (match) return t(`Visible buttons with names: ${match[1]}/${match[2]}.${match[3] ? " Sample limit reached." : ""}`, `Видимые кнопки с названием: ${match[1]}/${match[2]}.${match[3] ? " Достигнут предел выборки." : ""}`);
  } else if (id === "layout") {
    if (detail === "unmeasured") return t("Page width could not be measured.", "Не удалось измерить ширину страницы.");
    const match = /^width:(\d{1,10})\/(\d{1,10})$/.exec(detail);
    if (match) return t(`Page ${match[1]} px · viewport ${match[2]} px.`, `Страница: ${match[1]} пкс · область просмотра: ${match[2]} пкс.`);
  }
  return t("No measurement details saved.", "Подробности измерения не сохранены.");
}
function limits(t: Translate) {
  return t("Keep this window open and in front. Missed checks are not replayed. No model calls or automatic edits.", "Держите окно открытым на переднем плане. Пропущенные проверки не повторяются. Без вызовов моделей и автоматических правок.");
}
function storageWarning(t: Translate) {
  return t("Local storage unavailable. A checkpoint cannot be guaranteed.", "Локальное хранилище недоступно. Сохранение контрольной точки не гарантируется.");
}
function PersistenceWarning({ error, stopped }: { error: Controller["persistenceError"]; stopped: boolean }) {
  const { t } = useI18n();
  if (!error) return null;
  const message = error === "clear"
    ? t("Could not clear the checkpoint. An older checkpoint may still be restored on reload.", "Не удалось удалить контрольную точку. После перезагрузки может восстановиться старая запись.")
    : stopped ? t("Stopped in this window, but the stop was not saved. Reloading may restore an older active checkpoint.", "В этом окне проверка остановлена, но остановку не удалось сохранить. После перезагрузки может восстановиться старая активная проверка.")
    : t("Could not save the latest checkpoint. Reloading may restore an older checkpoint.", "Не удалось сохранить последнюю контрольную точку. После перезагрузки может восстановиться старая запись.");
  return <p className="qs-note" role="alert">{message}</p>;
}
function noFieldSubmit(e: KeyboardEvent<HTMLInputElement>) {
  if (e.key === "Enter" && !e.nativeEvent.isComposing) { e.preventDefault(); e.stopPropagation(); }
}
// A launcher can reveal an already mounted card. Restore a field the palette returned to,
// or focus the safe entry point; passive clock ticks and restored shifts must not move focus.
function useReviewFocus<T extends HTMLElement>(requestId: number, focusOnMount: boolean, contextId: string) {
  const target = useRef<T>(null), opener = useRef<HTMLElement | null>(null);
  const previous = useRef({ request: focusOnMount ? null : requestId, contextId });
  useLayoutEffect(() => {
    const reveal = previous.current.request !== requestId, navigated = previous.current.contextId !== contextId;
    previous.current = { request: requestId, contextId };
    if (!reveal && !navigated) return;
    const el = target.current, card = el?.closest("section");
    if (!el || !card || card.closest("[inert], [hidden]")) return;
    const active = el.ownerDocument.activeElement;
    // Navigation is not a QA request. Only disarm a card action that kept focus.
    if (!reveal && !(active instanceof HTMLButtonElement && card.contains(active))) return;
    if (active === el || (active instanceof HTMLInputElement && card.contains(active))) return;
    // Never restore Start, Stop or another disappearing card button on reveal/cancel.
    if (!card.contains(active)) opener.current = active instanceof HTMLElement && active !== el.ownerDocument.body ? active : null;
    el.focus(); // Also reveals this control in the scrollable conversation dock.
  }, [requestId, contextId]);
  return { target, opener };
}
function Proposal({ proposal, requestId, contextId, launch, cancelProposal, now, storageAvailable, persistenceError, shift }: Pick<Controller, "requestId" | "launch" | "cancelProposal" | "now" | "storageAvailable" | "persistenceError" | "shift"> & { proposal: NonNullable<Controller["proposal"]>; contextId: string }) {
  const { t, language } = useI18n(), id = useId();
  const [proposedAt] = useState(now);
  const [initialGoal] = useState(() => proposal.objective.trim() || t("Review this Studio workspace", "Проверить эту рабочую область Studio"));
  const [goal, setGoal] = useState(initialGoal), [minutes, setMinutes] = useState(String(proposal.minutes));
  useBeforeLeave(goal !== initialGoal || minutes !== String(proposal.minutes));
  const { target: input, opener } = useReviewFocus<HTMLInputElement>(requestId, true, contextId);
  const cleaned = goal.trim(), duration = Number(minutes);
  const validGoal = !!cleaned && isValidShiftObjective(cleaned);
  const validTime = Number.isInteger(duration) && duration >= 1 && duration <= 180;
  const cancel = () => {
    cancelProposal();
    const control = opener.current, doc = input.current?.ownerDocument;
    if (control?.isConnected && !control.closest("[hidden], [inert], :disabled") && control.checkVisibility?.({ visibilityProperty: true, opacityProperty: true }) !== false) {
      control.focus();
      if (doc?.activeElement === control) return;
    }
    input.current?.closest(".hc-chat")?.querySelector<HTMLTextAreaElement>(".hc-composer textarea")?.focus();
  };
  return <section className="qs-card" aria-labelledby={`${id}-title`}>
    <h3 className="qs-heading" id={`${id}-title`}><ListChecks size={16} aria-hidden="true" />{t("Start a local QA shift?", "Начать локальную проверку?")}</h3>
    <p>{t("Checks this Studio interface every 5 minutes: page language, button names and page width.", "Каждые 5 минут проверяет интерфейс Studio: язык страницы, названия кнопок и ширину страницы.")}</p>
    <div className="qs-fields">
      <label>{t("Objective", "Цель")}<input ref={input} type="text" value={goal} maxLength={MAX_OBJECTIVE_LENGTH} autoComplete="off" aria-invalid={!validGoal || undefined} aria-describedby={!validGoal ? `${id}-invalid-goal` : undefined}
        onChange={e => setGoal(e.target.value)} onKeyDown={noFieldSubmit} /></label>
      <label>{t("Duration (min)", "Время (мин)")}<input type="number" inputMode="numeric" min={1} max={180} step={1} value={minutes} aria-invalid={!validTime || undefined} aria-describedby={!validTime ? `${id}-invalid-time` : undefined}
        onChange={e => setMinutes(e.target.value)} onKeyDown={noFieldSubmit} /></label>
    </div>
    {!validGoal && <p className="qs-note" id={`${id}-invalid-goal`}>{t(`Describe the objective in plain words (up to ${MAX_OBJECTIVE_LENGTH} characters). Leave out links, paths and code.`, `Опишите цель словами (до ${MAX_OBJECTIVE_LENGTH} символов), без ссылок, путей и кода.`)}</p>}
    {!validTime && <p className="qs-note" id={`${id}-invalid-time`}>{t("Enter a whole number from 1 to 180 minutes.", "Введите целое число минут от 1 до 180.")}</p>}
    {validTime && <p>{t("Estimated end at proposal time: ", "Расчётное окончание на момент предложения: ")}<Time at={proposedAt + duration * 60_000} language={language} />. {t("The deadline is set on Start.", "Точный срок задаётся при запуске.")}</p>}
    <p>{limits(t)}</p>
    <p id={`${id}-consent`} className="qs-consent">{storageAvailable
      ? t("Starting saves a checkpoint in this tab: objective, deadline and check results. It survives reload but may be lost when the window is closed.", "При запуске в этой вкладке сохраняется контрольная точка: цель, срок и результаты проверок. Она переживёт перезагрузку, но может быть потеряна при закрытии окна.")
      : storageWarning(t)}</p>
    <PersistenceWarning error={persistenceError} stopped={shift?.status === "stopped"} />
    <div className="qs-actions"><button type="button" className="qs-primary" disabled={!validGoal || !validTime} aria-describedby={`${id}-consent`} onClick={() => launch(cleaned, duration)}>{t("Start local QA", "Начать локальную проверку")}</button>
      <button type="button" onClick={cancel}>{t("Cancel", "Отмена")}</button></div>
  </section>;
}

function Summary({ shift, open, setOpen, requestId, contextId, stop, clear, checkNow, now, storageAvailable, persistenceError }: Pick<Controller, "open" | "setOpen" | "requestId" | "stop" | "clear" | "checkNow" | "now" | "storageAvailable" | "persistenceError"> & { shift: QualityShift; contextId: string }) {
  const { t, language } = useI18n(), id = useId();
  const active = shift.status === "active", seconds = Math.max(0, Math.ceil((shift.deadline - now) / 1000));
  const minutes = Math.floor(seconds / 60), hours = Math.floor(minutes / 60);
  const clockMinutes = hours ? `${hours}:${String(minutes % 60).padStart(2, "0")}` : String(minutes);
  const remaining = `${clockMinutes}:${String(seconds % 60).padStart(2, "0")}`;
  const state = active ? t("Active", "Идёт") : shift.status === "stopped" ? t("Stopped", "Остановлена") : t("Completed", "Завершена");
  const last = shift.lastPassAt !== null ? <Time at={shift.lastPassAt} language={language} /> : t("Not checked yet", "Проверок ещё не было");
  const due = now >= shift.startedAt && now < shift.deadline && (shift.lastPassAt === null || now - shift.lastPassAt >= PASS_INTERVAL_MS);
  const { target: toggle } = useReviewFocus<HTMLButtonElement>(requestId, false, contextId);
  return <section className="qs-card" aria-label={t("Local QA shift", "Локальная проверка")}>
    <div className="qs-head"><button type="button" className="qs-toggle" ref={toggle} aria-expanded={open} aria-controls={`${id}-body`} onClick={() => setOpen(!open)}>
      <ChevronDown size={14} aria-hidden="true" /><strong>{t("Local QA", "Локальная проверка")}</strong>{" "}<span className="qs-state">{state}</span></button>
      {active && <button type="button" className="qs-stop" aria-label={t("Stop local QA", "Остановить локальную проверку")} onClick={() => { stop(); toggle.current?.focus({ preventScroll: true }); }}>{t("Stop", "Остановить")}</button>}
    </div>
    <p className="qs-goal"><span>{t("Fixed objective", "Фиксированная цель")} · </span><bdi>{shift.objective}</bdi></p>
    <div className="qs-meta">{active && <span className="qs-remaining" role="timer">{t(`${remaining} remaining`, `Осталось ${remaining}`)}</span>}
      <span>{t("Last check: ", "Последняя проверка: ")}{last}</span></div>
    <PersistenceWarning error={persistenceError} stopped={shift.status === "stopped"} />
    {!storageAvailable && !persistenceError && <p className="qs-note">{storageWarning(t)}</p>}
    <div id={`${id}-body`} hidden={!open} className="qs-body">
      <p>{t("Original deadline: ", "Исходный срок: ")}<Time at={shift.deadline} language={language} /></p>
      <p>{limits(t)}</p>
      <h4>{t("Latest evidence", "Последние результаты")}</h4>
      <ul className="qs-evidence">{checks.map(id => {
        const result = shift.byCheck[id], unresolved = shift.unresolved[id];
        return <li key={id}><div><strong>{checkName(id, t)}</strong><span className="qs-verdict" data-result={result?.status}>{result ? verdict(result.status, t) : t("Not checked", "Не проверено")}</span></div>
          {result && <p>{evidence(result, t)}</p>}
          {unresolved && result?.status === "skip" && <p>{t("Earlier failure remains open: ", "Предыдущая проблема не снята: ")}{evidence(unresolved, t)} <Time at={unresolved.at} language={language} /></p>}</li>;
      })}</ul>
      <div className="qs-meta"><span>{t(`Check runs: ${shift.passes}`, `Циклов проверки: ${shift.passes}`)}</span>
        <span>{t(`Passed: ${shift.counts.pass} · Failed: ${shift.counts.fail} · Skipped: ${shift.counts.skip}`, `Пройдено: ${shift.counts.pass} · Не пройдено: ${shift.counts.fail} · Пропущено: ${shift.counts.skip}`)}</span></div>
      {shift.history.length > 0 && <details className="qs-history"><summary>{t(`Recent runs (${shift.history.length})`, `Последние циклы (${shift.history.length})`)}</summary>
        <ol>{[...shift.history].reverse().map(entry => <li key={entry.at}><Time at={entry.at} language={language} /><span>{entry.observations.map(o => `${checkName(o.id, t)}: ${verdict(o.status, t)}`).join(" · ")}</span></li>)}</ol></details>}
      {shift.compactedPasses > 0 && <p>{t(`Earlier runs included in totals: ${shift.compactedPasses}.`, `Предыдущих циклов, учтённых в итогах: ${shift.compactedPasses}.`)}</p>}
      <div className="qs-actions">{active
        ? <button type="button" disabled={!due} onClick={checkNow}>{t("Check now", "Проверить сейчас")}</button>
        : <button type="button" onClick={clear}>{t("Clear local checkpoint", "Удалить локальную контрольную точку")}</button>}</div>
    </div>
  </section>;
}

export default function ShiftPanel({ contextId = "" }: { contextId?: string }) {
  const controller = useQualityShift();
  const branch = controller.proposal && controller.shift?.status !== "active" ? "proposal" : controller.shift ? "summary" : "empty";
  markQualityShiftRenderEntry(branch);
  useLayoutEffect(() => {
    // Layout effects run after this component's real commit; the fallback cannot produce this mark.
    markQualityShiftLifecycle(`${branch}-commit`);
    return () => { markQualityShiftLifecycle(`${branch}-cleanup`); };
  }, [branch]);
  if (controller.proposal && controller.shift?.status !== "active") return <Proposal key={controller.proposalRevision} {...controller} contextId={contextId} proposal={controller.proposal} />;
  return controller.shift ? <Summary {...controller} contextId={contextId} shift={controller.shift} /> : null;
}
