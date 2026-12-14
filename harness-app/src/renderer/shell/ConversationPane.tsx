import { Fragment, lazy, Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Activity, ArrowDown, CheckCheck, ChevronDown, ChevronRight, CircleDot, Clock3, Eye, FileDiff, Folder, ListTree, PanelRight, Quote, RotateCcw, Stethoscope, Terminal } from "lucide-react";
import AgentFace from "../components/AgentFace";
import BtwPopover, { useOptionalBtw } from "../components/BtwPopover";
import HarnessChibi from "../components/HarnessChibi";
import LocalReplyCard from "../components/LocalReplyCard";
import MarkdownErrorBoundary from "../components/MarkdownErrorBoundary";
import PermissionCard from "../components/PermissionCard";
import SuggestionChips from "../components/SuggestionChips";
import CyclePanel from "../cycle/components/CyclePanel";
import Composer from "./Composer";
import FirstRunChecklist from "./FirstRunChecklist";
import { useOptionalCycle } from "../cycle/store";

import { useStudio } from "../studio";
import { useI18n } from "../i18n";
import { chatCount } from "./chatCounts";
import { buildCheckpoints } from "./checkpoints";
import type { FileClaimInfo } from "./fileClaims";
import { appendQuoteToDraft, getSelectedTextWithin } from "./quoteSelection";
import "../styles/chat.css";

const ShiftPanel = lazy(() => import("../quality/ShiftPanel"));
const MarkdownView = lazy(() => import("../components/MarkdownView"));
const CheckpointRail = lazy(() => import("./CheckpointRail"));
const FileClaimBadge = lazy(() => import("./FileClaimBadge"));

type Studio = ReturnType<typeof useStudio>;
type Thread = NonNullable<Studio["thread"]>;
type Message = Thread["messages"][number];

function Greeting({ real }: { real: boolean }) {
  const { t } = useI18n(), hour = new Date().getHours();
  const greeting = hour < 5 ? t("Hello", "Доброй ночи") : hour < 12 ? t("Good morning", "Доброе утро") : hour < 18 ? t("Good afternoon", "Добрый день") : t("Good evening", "Добрый вечер");
  return <div className="hc-greeting">
    <HarnessChibi />
    <h2 className="hc-wordmark">Sqwidix</h2><p className="hc-salutation">{greeting}.</p>
    <p>{real ? t("Describe a task and choose Cycle to review its launch settings.", "Опишите задачу и выберите «Цикл», чтобы проверить параметры запуска.")
      : t("What would you like to work on? Describe a task to try in a local simulation.", "С чего начнём? Опишите задачу, чтобы попробовать её в локальной симуляции.")}</p>
  </div>;
}
function QuickActions({ openTab }: Pick<Studio, "openTab">) {
  const { t } = useI18n();
  return <div className="hc-quick" role="group" aria-label={t("Quick actions", "Быстрые действия")}>
    <button type="button" onClick={() => openTab("diff")}><FileDiff size={14} />{t("Review changes", "Просмотреть изменения")}</button>
    <button type="button" onClick={() => openTab("nodes")}><Stethoscope size={14} />{t("Diagnostics", "Диагностика")}</button>
  </div>;
}
function AssistantMessageRow({ text, id, selectedFragment, onQuote }: { text: string; id: string; selectedFragment: string; onQuote: (fragment: string) => void }) {
  const { t } = useI18n();
  return (
    <div className="hc-assistant" data-assistant-id={id}>
      <div className="hc-speaker">
        <AgentFace name="Sqwidix" status="idle" size={18} />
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
    case "thought": return <details className="hc-step hc-disclosure"><summary><ListTree size={15} /><span>{t("Explanatory step", "Описание шага")}</span>{duration && <small>{duration}</small>}<ChevronDown size={13} /></summary>
      <div className="hc-step-detail"><small>{t("This describes a step in the simulation, not the model’s reasoning.", "Это описание шага симуляции, а не рассуждения модели.")}</small><p>{text}</p></div></details>;
    case "tool": return <div className="hc-tool-group"><div className="hc-step"><Terminal size={15} /><span className="hc-step-name">{t("Activity", "Действие")}</span><span className="hc-tool-name">{text}</span></div>
      {duration && <div className="hc-step"><Clock3 size={15} /><span>{t(`Duration: ${duration}`, `Длительность: ${duration}`)}</span></div>}</div>;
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
  return <div className="hc-change"><button type="button" onClick={() => openTab("diff")}>
    <ChevronRight size={15} /><strong>{t(`${chatCount(language, changed.length, "file")} changed`, `Изменено: ${chatCount(language, changed.length, "file")}`)}</strong>
    {totals && <><span className="hc-insert">+{totals.plus}</span><span className="hc-delete">−{totals.minus}</span></>}
  </button><button type="button" disabled={!rollbackId} title={t("Review rollback in Diff", "Посмотреть откат во вкладке «Изменения»")} onClick={() => openTab("diff")}><RotateCcw size={13} />{t("Rollback review", "Посмотреть откат")}</button></div>;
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
          {thread.running && <div className="hc-step hc-working"><Activity size={15} /><span>{t("Working locally…", "Идёт локальная симуляция…")}</span></div>}
        </div>
        {finishSuggestions && <SuggestionChips chips={finishSuggestions} onSelect={prompt => studio.submit(prompt, "external")} />}
        <ChangeSummary diffs={studio.diffs} diffOrigin={studio.diffOrigin} rollbackId={studio.rollbackId} openTab={studio.openTab} />
      </div>
    </div>
    {away && <button type="button" className="hc-jump" aria-controls={transcriptId} onClick={() => {
      follow(true); sync(); scroll.current?.focus({ preventScroll: true });
    }}><ArrowDown size={14} aria-hidden="true" />{t("Jump to latest", "К последним")}</button>}
    {thread.messages.length > 0 && <Suspense fallback={null}><CheckpointRail points={checkpoints} previewIndex={previewIndex} onPreview={setPreviewIndex} /></Suspense>}
  </div>;
}
function ProgressPills({ thread, openTab }: { thread: Thread; openTab: Studio["openTab"] }) {
  const { t } = useI18n();
  const active = thread.agents.filter(agent => agent.status === "running" || agent.status === "waiting");
  return <div className="hc-pills" role="group" aria-label={t("Thread progress", "Ход работы")}>
    <button type="button" onClick={() => openTab("plan")}><CheckCheck size={15} /><span>{t("Completed", "Выполнено")} <b>{thread.completed}/{thread.total}</b></span></button>
    <button type="button" onClick={() => openTab("swarm")}>
      {active.length ? <span className="hc-face-stack" aria-hidden="true">{active.slice(0, 3).map((agent, i) => <span key={`${agent.name}:${i}`}><AgentFace name={agent.name} status={agent.status} size={17} /></span>)}</span> : <CircleDot size={14} />}
      <span>{t("Active", "Активных агентов:")} <b>{active.length}</b></span>
    </button>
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
export default function ConversationPane({ permission, claims }: { permission?: ReactNode; claims?: readonly FileClaimInfo[] } = {}) {
  const studio = useStudio(), { t } = useI18n();
  const { thread, folderName, diffs, openTab, tab, togglePane } = studio;
  const cycle = useOptionalCycle();
  const btw = useOptionalBtw();
  const current = cycle?.activeCycle?.folderId === studio.folderId ? cycle?.activeCycle : null;
  const visibleClaims = claims ?? current?.claims;
  const lastCycle = cycle?.runs.find(run => run.folderId === studio.folderId);
  return <section className="hc-chat" aria-label={t("Local chat", "Локальный чат")}>
    <header className="hc-header"><div className="hc-location"><h1 title={thread?.title}>{thread?.title || t("New task", "Новая задача")}</h1><span className="hc-folder" title={folderName}><Folder size={12} />{folderName || t("No folder", "Без папки")}</span>{visibleClaims && visibleClaims.length > 0 && <Suspense fallback={null}><FileClaimBadge claims={visibleClaims} tabId={thread?.id ?? "default"} /></Suspense>}</div>
      <div className="hc-header-tools">{cycle?.engineMode === "real" ? <span className="hc-offline" role="status">{t("Real mode", "Реальный режим")}<span className="hc-offline-long"> · {cycle.statusLoading ? t("Checking engine…", "Проверка движка…") : cycle.statusUnavailable ? t("Engine unavailable", "Движок недоступен") : t("Local engine", "Локальный движок")}</span></span> : <span className="hc-offline" title={t("Replies are simulated locally. No model or commands are run.", "Ответы симулируются локально. Модель и команды не запускаются.")}>{t("Simulation", "Симуляция")}</span>}
        <button type="button" aria-label={t("View local preview", "Открыть локальный предпросмотр")} title={t("View local preview", "Открыть локальный предпросмотр")} onClick={() => openTab("diff")}><Eye size={16} /></button>
        <button type="button" aria-label={t(`Diff (${diffs.length})`, `Изменения (${diffs.length})`)} title={t("Open Diff", "Открыть вкладку «Изменения»")} onClick={() => openTab("diff")}><FileDiff size={16} /><small>{diffs.length}</small></button>
        <button type="button" aria-label={tab !== null ? t("Close right pane", "Закрыть правую панель") : t("Open right pane", "Открыть правую панель")} aria-expanded={tab !== null} title={t("Toggle right pane", "Показать или скрыть правую панель")} onClick={togglePane}><PanelRight size={16} /></button>
      </div>
    </header>
    {thread && <ThreadLog key={thread.id} thread={thread} studio={studio} />}
    <div className={thread ? "hc-dock" : "hc-empty"}><div className="hc-column">
      {thread ? <ProgressPills thread={thread} openTab={openTab} /> : <><Greeting real={cycle?.engineMode === "real"} /><FirstRunChecklist /></>}
      {current?.idle === "stalled" && <p role="status">{t("Worker stalled", "Воркер простаивает")}</p>}
      {!!lastCycle?.suggestions?.length && !cycle?.midCycleLocked && <SuggestionChips chips={lastCycle.suggestions} onSelect={prompt => studio.setDraft(prompt)} />}
      {current?.checkpointStep !== undefined && <small>{t(`Durable checkpoint: step ${current.checkpointStep}`, `Сохранённая точка: шаг ${current.checkpointStep}`)}</small>}
      <CyclePanel folderId={studio.folderId} folderName={folderName} threadId={thread?.id ?? "default"} currentPermission={studio.permissionMode} />
      <Suspense fallback={null}><ShiftPanel contextId={thread?.id ?? `empty:${studio.folderId ?? "local"}`} /></Suspense><ApprovalSlot studio={studio} permission={permission} />{btw && <BtwPopover entry={btw.entry} onClose={btw.close} />}<Composer />
      {!thread && <QuickActions openTab={openTab} />}
    </div></div>
  </section>;
}
