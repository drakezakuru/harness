import { lazy, memo, Suspense, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import Icon from "../components/icons";
import SquidAvatar from "../components/SquidAvatar";
import MarkdownErrorBoundary from "../components/MarkdownErrorBoundary";
import type { CycleRunSnapshot, CycleSubagent } from "../cycle/types";
import { isTerminalCycle, subagentElapsedMs } from "../cycle/reducer";
import { useOptionalCycle } from "../cycle/store";
import { useI18n } from "../i18n";
import { buildCycleFeedRows, editDelta, feedIcon, filesChangedLabel, formatDuration, groupLabel, roleTitle, subagentState, type FeedGroup } from "./feedModel";

const MarkdownView = lazy(() => import("../components/MarkdownView"));
/** Maximum step-group rows shown by default; older groups fold behind an inline toggle (W049-01). */
export const FEED_VISIBLE_WINDOW = 20;

/** One service line: icon + grey caption + muted detail (`Думал 4 с ⌄`, `Выполнил 3 команды · …`). */
export const FeedLine = memo(function FeedLine({ icon, label, detail, delta, expandable, children, separated }: {
  icon: Parameters<typeof Icon>[0]["name"]; label: string; detail?: string; delta?: { added: number; removed?: number } | null;
  expandable?: boolean; children?: ReactNode; separated?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const disclosure = expandable && children !== undefined;
  return <div className={`hc-line${separated ? " sep" : ""}${disclosure ? " hc-line-toggle" : ""}`}>
    <Icon name={icon} />
    <button type="button" className="hc-line-label" aria-expanded={disclosure ? open : undefined} disabled={!disclosure}
      onClick={() => setOpen((v) => !v)}>
      <span>{label}</span>
      {delta && <span className="hc-line-delta"><span className="plus">+{delta.added}</span>{delta.removed !== undefined && <span className="minus"> −{delta.removed}</span>}</span>}
      {disclosure && <Icon name="chev" size={14} className="chev" />}
    </button>
    {detail && !disclosure && <span className="hc-line-detail">{detail}</span>}
    {disclosure && open && <div className="hc-think">{children}</div>}
  </div>;
});

const StepGroupLine = memo(function StepGroupLine({ group, language }: { group: FeedGroup; language: "en" | "ru" }) {
  const label = groupLabel(group, language);
  const last = group.details.at(-1) ?? "";
  // «Думал 4 с ⌄» expands into the reasoning; tool groups list their details.
  if (group.kind === "thought") {
    return <FeedLine icon="brain" label={thoughtLabel(group, language)} expandable>
      {group.details.filter((d) => d && !/^\d+\s*(с|s)$/i.test(d)).join("\n\n") || group.details.at(-1)}
    </FeedLine>;
  }
  if (group.kind === "edit") {
    const stats = editDelta(last);
    return <FeedLine icon="edit" label={label} detail={last.replace(/\s+\+\d+(\s+[-−]\d+)?\s*$/, "")} delta={stats} />;
  }
  const details = group.details.join(" · ");
  const parts = details.split(" · ").filter(Boolean);
  const hasMore = parts.length > 3;
  if (hasMore) {
    const preview = `${parts.slice(0, 3).join(" · ")} (+${parts.length - 3})`;
    return <FeedLine icon={feedIcon(group.kind)} label={`${label} · ${preview}`} expandable>
      <ul className="hc-line-all">{parts.map((part, idx) => <li key={`${idx}:${part}`}>{part}</li>)}</ul>
    </FeedLine>;
  }
  return <FeedLine icon={feedIcon(group.kind)} label={label} detail={details} />;
});

function thoughtLabel(group: FeedGroup, language: "en" | "ru"): string {
  const ru = language === "ru";
  const seconds = group.details.map((d) => Number(/^(\d+)\s*(с|s)?$/i.exec(d)?.[1] ?? NaN)).find((n) => Number.isFinite(n));
  const verb = group.live ? (ru ? "Думает" : "Thinking") : (ru ? "Думал" : "Thought");
  return seconds !== undefined ? `${verb} ${formatDuration(seconds * 1000, language)}` : verb;
}

/** Subagent row: role-coloured squid + name + goal + spinner/time/«готово»; a click opens its tab (W046-10). */
export const SubagentRow = memo(function SubagentRow({ child, language, open, active }: { child: CycleSubagent; language: "en" | "ru"; open: () => void; active?: boolean }) {
  const running = child.state === "running";
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!running) return;
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [running]);
  const elapsed = child.startedAt !== undefined || child.steps.length ? formatDuration(subagentElapsedMs(child, now), language) : "";
  const state = running ? elapsed : subagentState(child, language);
  return <button type="button" className={`hc-agent${active ? " open" : ""}`} onClick={open}
    aria-label={`${roleTitle(child.role, language)}: ${child.goal || child.role} — ${state}`}>
    <SquidAvatar color={child.color} label={undefined} />
    <span className="hc-agent-name" data-color={child.color ?? undefined}>{roleTitle(child.role, language)}</span>
    <span className="hc-agent-goal">{child.goal || child.role}</span>
    <span className="hc-agent-state">
      {running ? <span className="sq-spin" aria-hidden="true" /> : child.state === "failed" ? <Icon name="alert" size={14} /> : <Icon name="check" size={14} />}
      <span>{state}</span>
    </span>
  </button>;
});

const SubagentRowItem = memo(function SubagentRowItem({ child, language, onOpen }: {
  child: CycleSubagent; language: "en" | "ru"; onOpen: (child: CycleSubagent) => void;
}) {
  return <SubagentRow child={child} language={language} open={() => onOpen(child)} />;
});

/**
 * Borderless feed of a cycle run (W046-08 / W046-10, mock-up `running`): the user's goal as a right
 * bubble, the answer as plain markdown, service one-liners instead of `step-card`, subagent rows,
 * «Работа заняла …» with a divider, the files-changed line and the live «Работает N с».
 */
export default function CycleFeed({ run, language, openSubagent, openPlan, openFiles, onUndo }: {
  run: CycleRunSnapshot; language: "en" | "ru";
  openSubagent: (child: CycleSubagent) => void; openPlan: () => void; openFiles: () => void; onUndo?: () => void;
}) {
  const { t } = useI18n();
  const cycle = useOptionalCycle();
  const [now, setNow] = useState(Date.now());
  const live = !isTerminalCycle(run.state);
  useEffect(() => {
    if (!live) return;
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [live]);
  // The run does not report wall time: the clock starts when this feed mounts for the run.
  useEffect(() => {
    if (cycle?.engineMode !== "real" || !cycle.client || live || run.cycleDiff) return;
    let current = true;
    void cycle.client.invokeFrame("cycle.diff", { cycle: run.cycle }, run.folderId).then(frame => {
      const values = frame.entries;
      if (frame.cycle !== run.cycle || !Array.isArray(values)) return;
      const entries = values.filter((item): item is Record<string, unknown> => Boolean(item && typeof item === "object" && !Array.isArray(item)))
        .filter(item => typeof item.path === "string" && typeof item.status === "string")
        .map(item => ({ path: item.path as string, status: item.status as string,
          ...(typeof item.reason === "string" ? { reason: item.reason } : {}),
          ...(typeof item.rollback_status === "string" ? { rollbackStatus: item.rollback_status } : {}) }));
      if (current) cycle.updateCycleDiff(run.cycle, entries);
    }).catch(() => {});
    return () => { current = false; };
  }, [cycle?.client, cycle?.engineMode, run.cycle, run.folderId, run.cycleDiff, live]);
  const started = useRef<number>(Date.now());
  const [showEarlier, setShowEarlier] = useState(false);
  const [stepsExpanded, setStepsExpanded] = useState(false);
  const rows = useMemo(() => buildCycleFeedRows({ steps: run.steps, subagents: run.subagents }), [run.steps, run.subagents]);
  const stepRows = useMemo(() => rows.filter((r): r is Extract<typeof r, { kind: "steps" }> => r.kind === "steps"), [rows]);
  const subagentRows = useMemo(() => rows.filter((r): r is Extract<typeof r, { kind: "subagent" }> => r.kind === "subagent"), [rows]);
  const hiddenSteps = showEarlier ? 0 : Math.max(0, stepRows.length - FEED_VISIBLE_WINDOW);
  const visibleStepRows = hiddenSteps > 0 ? stepRows.slice(hiddenSteps) : stepRows;
  const elapsed = formatDuration(Math.max(0, now - started.current), language);
  const questions = run.pendingQuestions.length;
  const changed = run.cycleDiff?.length ?? run.fileChanges?.length ?? 0;
  const terminalLine = run.state === "stopped" ? t("Stopped", "Остановлено") : run.state === "error" || run.state === "crashed" ? t("Failed", "Ошибка") : null;
  const totalSteps = run.steps.length;
  const shouldCollapseSteps = !live && totalSteps > 1;
  const showStepDetails = !shouldCollapseSteps || stepsExpanded;
  const steerReceipts = run.steerReceipts?.filter(receipt => receipt.status !== "pending") ?? [];

  return <div className="hc-feed" data-feed={run.cycle}>
    <div className="hc-user"><span className="hc-sr">{t("You: ", "Вы: ")}</span>{run.goal}</div>
    {steerReceipts.length > 0 && <section aria-label={t("Guidance receipts", "Квитанции уточнений")}>
      {steerReceipts.map(receipt => <div key={receipt.requestId} className="hc-line" role="status">
        <span>{t("Guidance", "Уточнение")} · {receipt.status === "applied" ? t("Applied", "Применено") : t("Accepted", "Принято")} · <code>{receipt.requestId}</code></span>
      </div>)}
    </section>}
    {shouldCollapseSteps && (
      <button
        type="button"
        className="hc-line hc-line-toggle hc-steps-summary"
        aria-expanded={stepsExpanded}
        onClick={() => setStepsExpanded((v) => !v)}
      >
        <Icon name="chev" size={14} className="chev" />
        <span>
          {t(
            `Completed ${totalSteps} steps · ${changed} files changed`,
            `Выполнено ${totalSteps} шагов · изменено ${changed} файлов`,
          )}
        </span>
      </button>
    )}
    {showStepDetails && hiddenSteps > 0 && (
      <button type="button" className="hc-line hc-line-toggle hc-feed-more" onClick={() => setShowEarlier(true)}>
        <Icon name="chev" size={14} className="chev" />
        <span>{t(`Show earlier steps (+${hiddenSteps})`, `Показать более ранние шаги (+${hiddenSteps})`)}</span>
      </button>
    )}
    {showStepDetails && visibleStepRows.map((row, idx) => {
      const absIdx = hiddenSteps + idx;
      const firstDetail = row.group.details[0] ?? "";
      return (
        <div key={`s:${absIdx}:${row.group.kind}:${firstDetail}`} className="hc-step-block" data-step-index={absIdx} data-step-kind={row.group.kind}>
          <StepGroupLine group={row.group} language={language} />
          {onUndo && !live && (
            <button
              type="button"
              className="sq-btn sq-btn-s hc-step-rewind"
              aria-label={t(`Rewind step ${absIdx + 1}`, `Откатить шаг ${absIdx + 1}`)}
              onClick={() => {
                if (typeof window !== "undefined" && !window.confirm(t(`Rewind to step ${absIdx + 1}? Other steps remain in history.`, `Откатить шаг ${absIdx + 1}? История остальных шагов сохранится.`))) {
                  return;
                }
                onUndo();
              }}
            >
              {t("Rewind", "Откат")}
            </button>
          )}
        </div>
      );
    })}
    {subagentRows.map((row) => (
      <SubagentRowItem key={row.child.child_id} child={row.child} language={language} onOpen={openSubagent} />
    ))}

    {(questions > 0 || run.pendingPermission) && <FeedLine icon="q" label={questions > 0 ? `${t("Asking questions", "Задаёт вопросы")}${questions > 1 ? ` ${questions}` : ""}` : t("Permission needed", "Нужно разрешение")}
      detail={questions > 0 ? undefined : t("write in the workspace", "запись в рабочей папке")} />}
    {run.pendingPlan && <button type="button" className="hc-plan-card" onClick={openPlan}>
      <span className="hc-plan-card-title"><Icon name="list" />{t("Plan", "План")}</span>
      <span className="hc-plan-card-body">{run.pendingPlan.summary}</span>
      <span className="hc-plan-card-link">{t("Open plan →", "Открыть план →")}</span>
    </button>}

    {!live && (run.summary || terminalLine) && <div className="hc-worked">
      <FeedLine icon="clock" label={`${t("Worked for", "Работа заняла")} ${elapsed}`} separated />
      {run.summary && <div className="hc-assistant"><MarkdownErrorBoundary text={run.summary}><Suspense fallback={<p className="hc-plain">{run.summary}</p>}><MarkdownView text={run.summary} /></Suspense></MarkdownErrorBoundary></div>}
      {terminalLine && !run.summary && <p className="hc-plain">{terminalLine}</p>}
    </div>}

    {!live && <section className="hc-receipt" aria-label={t("Run receipt", "Итог запуска")}>
      <strong>{run.folderName} · {cycle?.engineMode === "fake" ? t("Simulation", "Симуляция") : t("Local core", "Локальное ядро")}</strong>
      {run.partial && <div role="alert">{t("Incomplete", "Неполный результат")} · {run.stopReason}</div>}
      {run.errorMessage && <div role="alert">{run.errorMessage}</div>}
      {run.evidence.map(check => <div key={check.check_id}>
        <code>{check.check_id}</code>: {check.status}{check.exit_code !== null && ` · exit ${check.exit_code}`}
        {check.error_code && check.error_code !== "ok" && ` · ${check.error_code}`}
      </div>)}
      {run.notChecked.length > 0 && <div>{t("Not checked", "Не проверено")}: {run.notChecked.join(", ")}</div>}
      {!run.evidence.length && !run.notChecked.length && <div>{t("No check results recorded", "Нет результатов проверок")}</div>}
      {run.limitations?.map((line, i) => <div key={i}>{t("Agent report", "Сообщение исполнителя")}: {line}</div>)}
      {run.cycleDiff?.slice(0, 6).map(file => <div key={file.path}><code>{file.path}</code> · {file.status}</div>)}
      {run.partial && <div>{t("Review the changes before retrying.", "Проверьте изменения перед повтором.")}</div>}
      {changed > 0 && <div className="hc-changed">
        <button type="button" className="hc-changed-main" onClick={openFiles}><Icon name="file" size={14} />{filesChangedLabel(changed, language)}</button>
        <button type="button" className="sq-btn sq-btn-s hc-changed-undo" disabled={!onUndo} onClick={onUndo}><Icon name="undo" size={13} />{t("Undo", "Отменить")}</button>
      </div>}
    </section>}

    {live && <div className="hc-working" role="status"><span className="sq-dots" aria-hidden="true" />{t("Working", "Работает")} {elapsed}</div>}
  </div>;
}
