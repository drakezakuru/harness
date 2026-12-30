import { Fragment, lazy, Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import Icon from "../components/icons";
import { Quote } from "lucide-react";
import BtwPopover, { useOptionalBtw } from "../components/BtwPopover";
import LocalReplyCard from "../components/LocalReplyCard";
import MarkdownErrorBoundary from "../components/MarkdownErrorBoundary";
import PermissionCard from "../components/PermissionCard";
import SuggestionChips from "../components/SuggestionChips";
import CyclePanel from "../cycle/components/CyclePanel";
import CyclePermissionCard from "../cycle/components/PermissionCard";
import PlanCard from "../cycle/components/PlanCard";
import QuestionCard from "../cycle/components/QuestionCard";
import { plural, waitingForDecision } from "./feedModel";
import type { CycleRunSnapshot } from "../cycle/types";
import Composer from "./Composer";
import { PREVIEW_FOLDER, runForFolder, useOptionalCycle } from "../cycle/store";

import { useStudio } from "../studio";
import { useI18n, useMessage } from "../i18n";
import { markQualityShiftLifecycle, qualityShiftLifecycleDiagnosticsEnabled, useQualityShift } from "../quality/useQualityShift";
import { chatCount } from "./chatCounts";
import CycleFeed from "./CycleFeed";
import { useEscapeLayer, useEscapeLayerStack } from "./escapeLayers";
import AgentFace from "../components/AgentFace";
import SquidAvatar from "../components/SquidAvatar";
import TranscriptExport from "../components/transcriptExport";
import { selectActiveSubagents, selectTaskProgress } from "../cycle/reducer";
import { buildCheckpoints } from "./checkpoints";
import type { FileClaimInfo } from "./fileClaims";
import { appendQuoteToDraft, getSelectedTextWithin } from "./quoteSelection";
import { cycleAgentTabId, cycleTabId } from "./cycleTabs";
import "../styles/chat.css";

const ShiftPanel = lazy(() => {
  const diagnostics = qualityShiftLifecycleDiagnosticsEnabled();
  if (diagnostics) markQualityShiftLifecycle("lazy-factory");
  const request = import("../quality/ShiftPanel");
  // Observational side reactions only. React receives the original Promise and owns component readiness.
  if (diagnostics) void request.then(
    () => markQualityShiftLifecycle("lazy-fulfilled"),
    () => markQualityShiftLifecycle("lazy-rejected"),
  );
  return request;
});
function ShiftPanelLoadingStatus() {
  const { shift } = useQualityShift(), { t } = useI18n();
  return shift ? <p role="status">{t("Loading local QA…", "Загрузка локальной проверки…")}</p> : null;
}
const MarkdownView = lazy(() => import("../components/MarkdownView"));
const CheckpointRail = lazy(() => import("./CheckpointRail"));
const FileClaimBadge = lazy(() => import("./FileClaimBadge"));

type Studio = ReturnType<typeof useStudio>;
type Thread = NonNullable<Studio["thread"]>;
type Message = Thread["messages"][number];

/** Empty screen (W046-12, mock-up `empty`): faint squid watermark + one greeting line; no Harness title or hint paragraphs. */
function Greeting() {
  const { t } = useI18n();
  return <div className="hc-greeting">
    <div className="hc-watermark" aria-hidden="true"><SquidAvatar mono size={120} /></div>
    <p className="hc-salutation">{t("Hello! Where shall we start?", "Здравствуйте! С чего начнём?")}</p>
  </div>;
}

/** Four prompt chips under the empty composer (W046-12, mock-up `empty`). */
const EMPTY_SUGGESTIONS = [
  { icon: "search" as const, en: "Debug a failing test", ru: "Разобрать падающий тест", promptEn: "Reproduce the failing test, find the root cause and propose an atomic fix.", promptRu: "Воспроизведи падающий тест, найди причину и предложи атомарную правку." },
  { icon: "file" as const, en: "Review changes", ru: "Ревью изменений", promptEn: "Review the current diff for bugs, secrets and edge cases without modifying files.", promptRu: "Проверь текущий diff на ошибки, секреты и крайние случаи без изменения файлов." },
  { icon: "list" as const, en: "Plan from issue", ru: "План по issue", promptEn: "Explore the codebase and draft a step-by-step implementation plan before editing.", promptRu: "Изучи код и составь пошаговый план реализации до внесения правок." },
  { icon: "clock" as const, en: "Overnight task", ru: "Задача на ночь", promptEn: "Run the scoped cleanup with a time budget and checkpoint progress.", promptRu: "Выполни аккуратную чистку в рамках лимита времени с контрольными точками." },
];
function QuickActions({ setDraft }: Pick<Studio, "setDraft">) {
  const { t } = useI18n();
  return <div className="hc-quick hc-suggest" role="group" aria-label={t("Suggestions", "Подсказки")}>
    {EMPTY_SUGGESTIONS.map((item) => <button key={item.en} type="button" className="hc-suggest-chip" onClick={() => setDraft(t(item.promptEn, item.promptRu))}>
      <Icon name={item.icon} size={14} />{t(item.en, item.ru)}
    </button>)}
  </div>;
}
function AssistantMessageRow({ text, id, selectedFragment, onQuote }: { text: string; id: string; selectedFragment: string; onQuote: (fragment: string) => void }) {
  const { t } = useI18n();
  return (
    <div className="hc-assistant" data-assistant-id={id}>
      <div className="hc-speaker">
        <strong>Sqwidix</strong>
        <span>{t("Local reply", "Локальный ответ")}</span>
        {selectedFragment && (
          <button
            type="button"
            className="hc-quote-btn"
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => {
              onQuote(selectedFragment);
              window.getSelection()?.removeAllRanges();
            }}
          >
            <Quote size={12} aria-hidden="true" />
            <span>{t("Quote into input", "Цитировать в ввод")}</span>
          </button>
        )}
      </div>
      <MarkdownErrorBoundary text={text}>
        <Suspense fallback={<p className="hc-plain">{text}</p>}><MarkdownView text={text} /></Suspense>
      </MarkdownErrorBoundary>
    </div>
  );
}
function MessageRow({ message, theme, submit, onQuote, selectedFragment }: { message: Message; selectedFragment: string; onQuote: (fragment: string) => void } & Pick<Studio, "theme" | "submit">) {
  const { t, language } = useI18n(), { role, text, seconds, card } = message;
  const duration = typeof seconds === "number" && Number.isFinite(seconds) && seconds >= 0 ? t(`${seconds.toLocaleString(language)}s`, `${seconds.toLocaleString(language)} с`) : "";
  switch (role) {
    case "user": return <div className="hc-user"><span className="hc-sr">{t("You: ", "Вы: ")}</span>{text}</div>;
    case "thought": return <details className="hc-step hc-disclosure"><summary><Icon name="brain" size={15} /><span>{duration ? t(`Thought ${duration}`, `Думал ${duration}`) : t("Thought", "Думал")}</span><Icon name="chev" size={14} /></summary>
      <div className="hc-think"><p>{text}</p></div></details>;
    case "tool": return <div className="hc-line"><Icon name="cmd" size={15} /><span className="hc-line-label">{t("Activity", "Действие")}</span><span className="hc-line-detail">{text}{duration ? ` · ${duration}` : ""}</span></div>;
    case "card": if (card) return <LocalReplyCard card={card} summary={text} theme={theme} onAction={submit} />;
      return <p className="hc-plain">{text}</p>;
    case "assistant": return <AssistantMessageRow text={text} id={message.id} selectedFragment={selectedFragment} onQuote={onQuote} />;
  }
}
const changedStatuses = new Set(["added", "modified", "deleted", "renamed", "conflict"]);
function ChangeSummary({ diffs, diffOrigin, rollbackId, openTab }: Pick<Studio, "diffs" | "diffOrigin" | "rollbackId" | "openTab">) {
  const { t, language } = useI18n();
  const changed = useMemo(() => diffOrigin === "preview" || diffOrigin === "none" ? [] : diffs.filter(f =>
    changedStatuses.has(f.status) || (diffOrigin === "patch" && (f.status === "copied" || f.status === "metadata"))), [diffs, diffOrigin]);
  const totals = useMemo(() => {
    let plus = 0, minus = 0, counted = false;
    for (const file of changed) {
      let inHunk = false;
      for (const line of (file.unified_diff ?? "").split("\n")) {
        if (line.startsWith("@@ ")) { inHunk = true; counted = true; }
        else if (line.startsWith("diff --git ")) inHunk = false;
        else if (inHunk && line[0] === "+") plus++;
        else if (inHunk && line[0] === "-") minus++;
      }
    }
    return counted ? { plus, minus } : null;
  }, [changed]);
  if (!changed.length) return null;
  return <div className="hc-changed"><button type="button" className="hc-changed-main" onClick={() => openTab("diff")}><Icon name="file" size={14} /><strong>{t(`${chatCount(language, changed.length, "file")} changed`, `${changed.length} ${plural(changed.length, "файл изменён", "файла изменены", "файлов изменено")}`)}</strong>{totals && <><span className="hc-insert">+{totals.plus}</span><span className="hc-delete">−{totals.minus}</span></>}</button><button type="button" className="sq-btn sq-btn-s hc-changed-undo" disabled={!rollbackId} title={t("Review rollback in Diff", "Посмотреть откат во вкладке «Изменения»")} onClick={() => openTab("diff")}><Icon name="undo" size={13} />{t("Undo", "Отменить")}</button></div>;
}
// scrollTop can be fractional even though scrollHeight and clientHeight are integers.
const atLatest = (el: HTMLElement) => el.scrollHeight - el.clientHeight - el.scrollTop <= 1;
function ThreadLog({ thread, studio }: { thread: Thread; studio: Studio }) {
  const { t } = useI18n(), transcriptId = useId();
  const scroll = useRef<HTMLDivElement>(null), column = useRef<HTMLDivElement>(null);
  const [selected, setSelected] = useState<{ id: string; text: string } | null>(null);
  const syncSelection = useCallback(() => {
    const node = window.getSelection()?.anchorNode;
    const element = node instanceof Element ? node : node?.parentElement;
    const row = element?.closest<HTMLElement>("[data-assistant-id]");
    const text = row && column.current?.contains(row) ? getSelectedTextWithin(row) : "";
    setSelected(text && row?.dataset.assistantId ? { id: row.dataset.assistantId, text } : null);
  }, []);
  useEffect(() => {
    document.addEventListener("selectionchange", syncSelection);
    return () => document.removeEventListener("selectionchange", syncSelection);
  }, [syncSelection]);
  const following = useRef(true), [away, setAway] = useState(false);
  const anchor = useRef<{ row: Element; offset: number; contentTop: number; width: number } | null>(null);
  const ownScrollTop = useRef(0);
  const messageCount = useRef(thread.messages.length);
  const [previewIndex, setPreviewIndex] = useState<number | null>(null);
  const checkpoints = useMemo(() => buildCheckpoints(thread.messages, { running: thread.running }), [thread.messages, thread.running]);
  // Preview is read-only: it only dims the messages after the selected step.
  useLayoutEffect(() => {
    const rows = column.current?.querySelectorAll(".hc-messages > *") ?? [];
    const cut = previewIndex === null ? Infinity : (checkpoints[previewIndex]?.end ?? Infinity);
    rows.forEach((row, i) => row.classList.toggle("hc-dim", i > cut));
  }, [previewIndex, checkpoints, thread.messages]);
  const follow = useCallback((next: boolean) => {
    if (next) anchor.current = null;
    if (following.current === next) return;
    following.current = next;
    setAway(!next);
  }, []);
  const sync = useCallback(() => {
    const el = scroll.current;
    if (!el) return;
    if (following.current) {
      el.scrollTop = el.scrollHeight;
    } else {
      // A language/width change can reflow several earlier rows in one render.
      // Keep the same visible message, not the previous raw scrollTop.
      const saved = anchor.current;
      if (saved?.row.isConnected && el.contains(saved.row)) {
        const offset = saved.row.getBoundingClientRect().top - el.getBoundingClientRect().top;
        const contentTop = offset + el.scrollTop;
        if (Math.abs(offset - saved.offset) > 0.5) el.scrollTop = contentTop - saved.offset;
        // Reflow can clamp the scroll position if the viewport grows.
        anchor.current = { ...saved, offset: contentTop - el.scrollTop, contentTop, width: el.clientWidth };
      }
      if (atLatest(el)) follow(true);
    }
    ownScrollTop.current = el.scrollTop;
  }, [follow]);
  const rememberScroll = (el: HTMLDivElement) => {
    const saved = anchor.current;
    if (saved?.row.isConnected && el.contains(saved.row)) {
      const contentTop = saved.row.getBoundingClientRect().top - el.getBoundingClientRect().top + el.scrollTop;
      if (saved.width !== el.clientWidth || Math.abs(contentTop - saved.contentTop) > 0.5) {
        sync(); // A scroll event caused by layout must not recapture the anchor before ResizeObserver runs.
        return;
      }
    }
    if (Math.abs(ownScrollTop.current - el.scrollTop) < 0.1) return;
    ownScrollTop.current = el.scrollTop;
    const latest = atLatest(el);
    follow(latest);
    if (latest) return;
    const top = el.getBoundingClientRect().top;
    const rows = column.current?.querySelectorAll(".hc-messages > :not(.hc-working)") ?? [];
    for (const row of rows) {
      const rect = row.getBoundingClientRect();
      if (rect.bottom > top + 0.5) {
        const offset = rect.top - top;
        anchor.current = { row, offset, contentTop: offset + el.scrollTop, width: el.clientWidth };
        return;
      }
    }
    anchor.current = null;
  };

  useLayoutEffect(() => {
    // A send appends a user row AND an activity. A translation replaces rows with the same IDs.
    if (thread.messages.slice(messageCount.current).some(m => m.role === "user")) follow(true);
    messageCount.current = thread.messages.length;
    sync();
  }, [thread.messages, follow, sync]);
  useLayoutEffect(() => {
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(sync);
    observer.observe(scroll.current!); // window, inspector, composer, or approval changes
    observer.observe(column.current!); // Suspense reveal, card, wrapping, or change summary
    return () => observer.disconnect();
  }, [sync]);

  const handleQuote = useCallback((fragment: string) => {
    setSelected(null);
    studio.setDraft(appendQuoteToDraft(studio.draft, fragment));
    document.querySelector<HTMLTextAreaElement>(".hc-composer textarea")?.focus();
  }, [studio]);
  const lastMessage = thread.messages.at(-1);
  const finishSuggestions = !thread.running && lastMessage?.suggestions?.length ? lastMessage.suggestions : null;

  return <div className="hc-transcript-frame">
    <div ref={scroll} id={transcriptId} className="hc-transcript" role="region" tabIndex={0}
      aria-label={t("Chat transcript", "Лента чата")} data-reading-history={away || undefined}
      onScroll={e => rememberScroll(e.currentTarget)}>
      <div ref={column} className="hc-column hc-thread">
        <div className="hc-thread-label"><span />{t("Thread history", "История треда")}<span /></div>
        <div className="hc-messages" role="log" onMouseUp={syncSelection} onKeyUp={syncSelection} aria-label={t("Conversation history", "История диалога")} aria-relevant="additions" aria-live="polite">
          {thread.messages.map(message => <MessageRow key={message.id} message={message} theme={studio.theme} submit={studio.submit} selectedFragment={selected?.id === message.id ? selected.text : ""} onQuote={handleQuote} />)}
          {thread.running && <div className="hc-working" role="status"><span className="sq-dots" aria-hidden="true" />{t("Working…", "Работает…")}</div>}
        </div>
        {finishSuggestions && <SuggestionChips chips={finishSuggestions} onSelect={prompt => studio.submit(prompt, "external")} />}
        <ChangeSummary diffs={studio.diffs} diffOrigin={studio.diffOrigin} rollbackId={studio.rollbackId} openTab={studio.openTab} />
      </div>
    </div>
    {away && <button type="button" className="hc-jump" aria-controls={transcriptId} onClick={() => {
      follow(true); sync(); scroll.current?.focus({ preventScroll: true });
    }}><Icon name="down" size={14} />{t("Jump to latest", "К последним")}</button>}
    {thread.messages.length > 0 && <Suspense fallback={null}><CheckpointRail points={checkpoints} previewIndex={previewIndex} onPreview={setPreviewIndex} /></Suspense>}
  </div>;
}
/** Progress of the local example thread, in the same pill grammar as the cycle: «Задачи N/M» → plan, «Активно N» → swarm. */
function ProgressPills({ thread, openTab }: { thread: Thread; openTab: Studio["openTab"] }) {
  const { t } = useI18n();
  const active = thread.agents.filter((agent) => agent.status === "running" || agent.status === "waiting");
  if (!thread.total && !thread.agents.length) return null;
  return <div className="hc-pills" role="group" aria-label={t("Thread progress", "Ход работы")}>
    <button type="button" className="sq-chip hc-pill" onClick={() => openTab("plan")}><Icon name="check" size={14} />{t("Tasks", "Задачи")} <b>{thread.completed}/{thread.total}</b></button>
    <button type="button" className="sq-chip hc-pill" onClick={() => openTab("swarm")} title={t("Active agents", "Активные агенты")}>
      {active.length ? <span className="hc-face-stack" aria-hidden="true">{active.slice(0, 3).map((agent, i) => <span key={`${agent.name}:${i}`}><AgentFace name={agent.name} status={agent.status} size={17} /></span>)}</span> : <Icon name="dot" size={14} />}
      {t("Active", "Активно")} <b>{active.length}</b>
    </button>
  </div>;
}
/** Floating pills above the composer (W046-10): «Задачи N/M» with the task list and «Активно N» with the avatar stack. */
export function CyclePills({ run, language }: { run: CycleRunSnapshot; language: "en" | "ru" }) {
  const { t } = useI18n();
  const progress = selectTaskProgress(run);
  const active = selectActiveSubagents(run);
  const finished = run.subagents.length - active.length;
  const [open, setOpen] = useState(false);
  if (!progress && !run.subagents.length) return null;
  return <div className="hc-pills" role="group" aria-label={t("Cycle progress", "Ход цикла")}>
    {progress && <span className="hc-pill-anchor">
      <button type="button" className="sq-chip hc-pill" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <Icon name="check" size={14} />{t("Tasks", "Задачи")} <b>{progress.done}/{progress.total}</b>
      </button>
      {open && <div className="sq-popover hc-popover-up hc-pill-popover" role="dialog" aria-label={t("Tasks", "Задачи")}>
        <ul className="hc-task-list">{progress.items.map((item) => <li key={item.id} data-done={item.done || undefined} data-active={item.active || undefined}>
          <Icon name={item.done ? "check" : item.active ? "clock" : "right"} size={13} /><span>{item.title}</span></li>)}</ul>
        {/* The core has no todo event yet: the pill never passes subagents off as engine tasks. */}
        <div className="sq-menu-hint">{progress.source === "subagents" ? t("Counted by subagents", "Считается по субагентам") : t("Engine task list", "Список задач движка")}</div>
      </div>}
    </span>}
    {run.subagents.length > 0 && <span className="hc-pill hc-pill-static" title={active.length ? t("Active subagents", "Активные субагенты") : t("Finished subagents", "Завершённые субагенты")}>
      <span className="hc-face-stack" aria-hidden="true">{(active.length ? active : run.subagents).slice(0, 3).map((child) => <span key={child.child_id}><SquidAvatar color={child.color} size={18} /></span>)}</span>
      {active.length ? <>{t("Active", "Активно")} <b>{active.length}</b></> : <>{t("Finished", "Готово")} <b>{finished}</b></>}
    </span>}
  </div>;
}

/** The owner's decision cards take the place of the composer while the cycle waits (W046-09). */
function DecisionSlot({ run }: { run: CycleRunSnapshot }) {
  const { stopCycle } = useOptionalCycle() ?? { stopCycle: undefined };
  const { t } = useI18n();
  const { openTab } = useStudio();
  return <div className="hc-decide-slot">
    <PlanCard key={`plan:${run.cycle}:${run.pendingPlan?.plan_id ?? ""}`} />
    <CyclePermissionCard key={`permission:${run.cycle}:${run.pendingPermission?.permission_id ?? ""}`} />
    <QuestionCard key={`question:${run.cycle}:${run.pendingQuestions[0]?.question_id ?? ""}`} />
    <div className="hc-decide-tools">
      {run.pendingPlan && <button type="button" className="sq-chip" onClick={() => openTab(cycleTabId("cycle-plan", run.cycle))}><Icon name="list" size={14} />{t("Open plan →", "Открыть план →")}</button>}
      {stopCycle && <button type="button" className="sq-icon-btn" aria-label={t("Stop", "Остановить")} title={t("Stop the cycle", "Остановить цикл")} onClick={() => void stopCycle(run.cycle, "graceful")}><Icon name="stop" size={14} /></button>}
    </div>
  </div>;
}

function ApprovalSlot({ studio, permission }: { studio: Studio; permission?: ReactNode }) {
  const { approval, resolveApproval, submit } = studio;
  if (!approval) return null;
  // Only the host owns the workspace approval, its controls, and its effects.
  if (approval.source === "workspace") return <Fragment key={approval.id}>{permission}</Fragment>;
  if (approval.source !== "studio" || approval.localOnly !== true) return null;
  return <PermissionCard key={approval.id} approval={approval} decide={resolveApproval} steer={submit} />;
}
export default function ConversationPane({ permission, claims, presetCards, onSavePreset }: { permission?: ReactNode; claims?: readonly FileClaimInfo[]; presetCards?: ReactNode; onSavePreset?: () => void } = {}) {
  const studio = useStudio(), { t, language } = useI18n();
  const { thread, folderName, diffs, openTab, tab, togglePane, native } = studio;
  // «Предпросмотр изменений» opens the Diff tab without issuing a surprise RPC; loading a snapshot
  // (or example) stays an explicit action inside the Diff tab.
  const openDiff = useCallback(() => { openTab("diff"); }, [openTab]);
  const cycle = useOptionalCycle();
  const btw = useOptionalBtw();
  // The run of this workspace: the folder's active cycle, or the preview run when no project is selected.
  const current = runForFolder(cycle, studio.folderId);
  const folderKey = studio.folderId ?? PREVIEW_FOLDER;
  const visibleClaims = claims ?? current?.claims;
  const lastCycle = cycle?.runs.find(run => run.folderId === folderKey);
  const live = current && !["stopped", "completed", "error", "crashed"].includes(current.state);
  const [menuOpen, setMenuOpen] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);
  // Reset when the thread changes without stealing focus from a now-absent Share button.
  useEffect(() => { setShareOpen(false); }, [thread?.id]);
  const taskMenu = useRef<HTMLDetailsElement>(null);
  const shareAnchor = useRef<HTMLSpanElement>(null), shareButton = useRef<HTMLButtonElement>(null);
  const closeShare = useCallback(() => {
    setShareOpen(false);
    shareButton.current?.focus({ preventScroll: true });
  }, []);
  const escapeStack = useEscapeLayerStack();
  useEscapeLayer("conversation-share", shareOpen, closeShare);
  useEffect(() => {
    if (!shareOpen || escapeStack) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229 || e.key.toLowerCase() !== "escape") return;
      if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
      e.preventDefault();
      closeShare();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [shareOpen, escapeStack, closeShare]);
  useEffect(() => {
    if (!shareOpen) return;
    const onPointerDown = (e: Event) => {
      if (!shareAnchor.current?.contains(e.target as Node | null)) closeShare();
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("mousedown", onPointerDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("mousedown", onPointerDown);
    };
  }, [shareOpen, closeShare]);
  const { requestRollback, rollbackId } = studio;
  const activeRollbackRun = current && (cycle?.engineMode === "fake" ? current.rewindPoints.length > 0 : Boolean(cycle?.client && !live));
  const engineLabel = cycle?.engineMode === "real"
    ? cycle.statusLoading ? t("Checking engine…", "Проверка движка…") : cycle.statusUnavailable ? t("Engine unavailable", "Движок недоступен")
      : cycle.networkPolicy === "gate" ? t("Local core · network gated", "Локальное ядро · сеть по запросу") : t("Local core · network closed", "Локальное ядро · сеть закрыта")
    : t("Local core · simulation", "Локальное ядро · симуляция");
  const openCycleStatus = useCallback(() => { if (current) openTab(cycleTabId("cycle-status", current.cycle)); }, [current, openTab]);
  const openPlan = useCallback(() => { if (current) openTab(cycleTabId("cycle-plan", current.cycle)); }, [current, openTab]);
  const openCycleDiff = useCallback(() => { if (current) openTab(cycleTabId("cycle-diff", current.cycle)); }, [current, openTab]);
  const openCycleRewind = useCallback(() => { if (current) openTab(cycleTabId("cycle-rewind", current.cycle)); }, [current, openTab]);
  const openSubagent = useCallback((child: { child_id: string; role: string; goal: string }) => {
    if (current) openTab(cycleAgentTabId(current.cycle, child.child_id));
  }, [current, openTab]);
  const handleTogglePane = useCallback(() => {
    if (tab !== null) togglePane();
    else if (current) openCycleStatus();
    else togglePane();
  }, [tab, current, openCycleStatus, togglePane]);

  return <section className="hc-chat" aria-label={t("Task", "Задача")}>
    <header className="hc-header" data-narrow={tab !== null || undefined}>
      <Icon name="folder" className="hc-header-folder" />
      <h1 title={thread?.title ?? current?.goal}>{thread?.title || current?.goal || t("New task", "Новая задача")}</h1>
      <details className="hc-task-menu" ref={taskMenu} open={menuOpen}
        onToggle={(e) => setMenuOpen(e.currentTarget.open)}
        onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setMenuOpen(false); }}
        onKeyDown={(e) => { if (e.key === "Escape" && taskMenu.current?.open) { e.preventDefault(); e.stopPropagation(); setMenuOpen(false); taskMenu.current?.querySelector("summary")?.focus(); } }}>
        <summary className="sq-icon-btn" role="button" aria-label={t("Task menu", "Меню задачи")} title={t("Task menu", "Меню задачи")}><Icon name="more" /></summary>
        <div className="sq-popover hc-popover-down hc-menu" role="menu" aria-label={t("Task menu", "Меню задачи")}>
          {/* The item disappears with the menu: park focus on the `···` button first, so a pane opened
              from here (and closed later) returns focus to a control that still exists. */}
          {(() => {
            const run = (action: () => void) => () => { setMenuOpen(false); taskMenu.current?.querySelector("summary")?.focus({ preventScroll: true }); action(); };
            return <>
              {current && <button type="button" onClick={run(openCycleStatus)}><Icon name="pulse" size={15} />{t("Cycle details", "Детали цикла")}</button>}
              <button type="button" onClick={run(openDiff)}><Icon name="file" size={15} />{t("View change preview", "Предпросмотр изменений")}</button>
              {thread && <button type="button" onClick={run(() => openTab("plan"))}><Icon name="list" size={15} />{t("Thread plan", "План")}</button>}
              {thread && onSavePreset && <button type="button" onClick={run(onSavePreset)}><Icon name="bookmark" size={15} />{t("Save as preset", "Сохранить как пресет")}</button>}
            </>;
          })()}
        </div>
      </details>
      <span className="hc-header-r">
        {visibleClaims && visibleClaims.length > 0 && <Suspense fallback={null}><FileClaimBadge claims={visibleClaims} tabId={thread?.id ?? "default"} /></Suspense>}
        {/* A persistent label, not a live region: announcing it on every render would drown real status messages. */}
        <span className="hc-status-pill" title={engineLabel}><i data-state={cycle?.statusUnavailable ? "bad" : "ok"} /><span>{engineLabel}</span></span>
        {thread && thread.messages.length > 0 && <span className="hc-popover-anchor" ref={shareAnchor}>
          <button ref={shareButton} type="button" className="sq-icon-btn" aria-label={t("Share", "Поделиться")} title={t("Share transcript", "Поделиться перепиской")} aria-expanded={shareOpen}
            onClick={() => { if (shareOpen) closeShare(); else { setShareOpen(true); shareButton.current?.focus({ preventScroll: true }); } }}><Icon name="share" /></button>
          <TranscriptExport key={thread.id} thread={thread} native={native} open={shareOpen} menuAction={(run) => { closeShare(); run(); }} />
        </span>}
        <button type="button" className="sq-icon-btn" aria-label={t("Open terminal", "Открыть терминал")} title={t("Terminal", "Терминал")} onClick={() => openTab("review")}><Icon name="term" /></button>
        <button type="button" className="sq-icon-btn" aria-label={tab !== null ? t("Close right pane", "Закрыть правую панель") : t("Open right pane", "Открыть правую панель")} aria-expanded={tab !== null}
          title={`${t("Toggle right pane", "Показать или скрыть правую панель")} (Ctrl+Alt+B)`} onClick={handleTogglePane}><Icon name="pane" /></button>
      </span>
    </header>
    {thread && !current && <ThreadLog key={thread.id} thread={thread} studio={studio} />}
    {current && <div className="hc-cycle-scroll"><div className="hc-column hc-thread">
      <CycleFeed key={current.cycle} run={current} language={language} openSubagent={openSubagent} openPlan={openPlan} openFiles={openCycleDiff}
        onUndo={activeRollbackRun ? openCycleRewind : undefined} />
    </div></div>}
    <div className={thread || current ? "hc-dock" : "hc-empty"}><div className="hc-column">
      {!thread && !current && <Greeting />}
      {current && live ? <CyclePills run={current} language={language} /> : thread && !current ? <ProgressPills thread={thread} openTab={openTab} /> : null}
      {current?.idle === "stalled" && <p role="status">{t("Worker stalled", "Воркер простаивает")}</p>}
      {!!lastCycle?.suggestions?.length && !cycle?.midCycleLocked && <SuggestionChips chips={lastCycle.suggestions} onSelect={prompt => studio.setDraft(prompt)} />}
      {current?.checkpointStep !== undefined && <small>{t(`Durable checkpoint: step ${current.checkpointStep}`, `Сохранённая точка: шаг ${current.checkpointStep}`)}</small>}
      <CyclePanel folderId={studio.folderId} folderName={folderName} threadId={thread?.id ?? "default"} />
      <Suspense fallback={<ShiftPanelLoadingStatus />}><ShiftPanel contextId={thread?.id ?? `empty:${studio.folderId ?? "local"}`} /></Suspense><ApprovalSlot studio={studio} permission={permission} />{btw && <BtwPopover entry={btw.entry} onClose={btw.close} />}
      {current && waitingForDecision(current) && !["starting", "recovering", "stopping"].includes(current.state)
        ? <DecisionSlot run={current} />
        : <Composer narrow={tab !== null} />}
      {!thread && !current && <QuickActions setDraft={studio.setDraft} />}
      {!thread && !current && presetCards}
    </div></div>
  </section>;
}
