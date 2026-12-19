import { lazy, Suspense, useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { Activity, ArrowUpRight, BookOpen, ChevronRight, CircleAlert, CircleCheck, ClipboardList, FileDiff, GitFork, Layers, ListChecks, Monitor, NotebookPen, PanelRightClose, ScanLine, SquareStack, X } from "lucide-react";
import { useI18n } from "../i18n";
import { useStudio, type StudioThread, type TabId } from "../studio";
import Icon from "../components/icons";
import { plural } from "./feedModel";

/** «N сообщений» for the context counter of the right pane (moved out of the composer, W046-06). */
function chatCount(t: Translate, count: number): string {
  return `${count} ${t(count === 1 ? "message" : "messages", plural(count, "сообщение", "сообщения", "сообщений"))}`;
}
import AgentFace from "../components/AgentFace";
import HiveGraph, { roleName } from "../components/HiveGraph";
import { useParticipantNote } from "../studio/participantNotes";
import "../styles/inspectors.css";

const StudioDiffViewer = lazy(() => import("../components/StudioDiffViewer"));
const ConversationTabsPanel = lazy(() => import("./ConversationTabsPanel"));

type Agent = StudioThread["agents"][number];
type Translate = ReturnType<typeof useI18n>["t"];
const statuses = {
  idle: ["Queued", "В очереди"], running: ["Working", "В работе"], waiting: ["Waiting", "Ожидает"],
  done: ["Done", "Завершён"], failed: ["Failed", "Ошибка"], stopped: ["Stopped", "Остановлен"],
} as const satisfies Record<Agent["status"], readonly [string, string]>;
function statusLabel(status: Agent["status"], t: Translate) {
  const [en, ru] = statuses[status];
  return t(en, ru);
}
const columns = [
  { id: "queued", labels: ["Queued", "В очереди"], statuses: ["idle"] },
  { id: "working", labels: ["Working", "В работе"], statuses: ["running"] },
  { id: "waiting", labels: ["Waiting", "Ожидание"], statuses: ["waiting", "stopped"] },
  { id: "review", labels: ["Review", "На проверке"], statuses: ["failed"] },
  { id: "done", labels: ["Done", "Готово"], statuses: ["done"] },
] satisfies { id: string; labels: [string, string]; statuses: Agent["status"][] }[];
const modes = [["overview", "Overview", "Обзор"], ["graph", "Hive Graph", "Граф роя"], ["kanban", "Kanban", "Канбан"]] as const;
const filters = [["all", "All", "Все"], ["tool", "Tool", "Инструменты"], ["thought", "Thought", "Размышления"]] as const;
function tabName(id: TabId, t: Translate) {
  switch (id) {
    case "diff": return t("Diff", "Изменения");
    case "swarm": return t("Swarm", "Рой");
    case "nodes": return t("Nodes", "Узлы");
    case "plan": return t("Plan", "План");
    case "review": return t("Materials", "Материалы");
    default: return id.slice(6); // The agent name is authored data, even when it matches another tab's label.
  }
}

function NoThread() {
  const { t } = useI18n();
  return <div className="si-empty"><BookOpen /><strong>{t("No thread selected", "Тред не выбран")}</strong><p>{t("Open a local thread to see its snapshot.", "Откройте локальный тред, чтобы посмотреть его снимок.")}</p></div>;
}
function Progress({ thread }: { thread: StudioThread }) {
  const { t } = useI18n();
  const { completed, total } = thread;
  return <div className="si-progress"><div className="si-row"><ListChecks size={16} /><strong>{t("Thread steps", "Шаги треда")}</strong><small className="si-push">{completed} / {total}</small></div>
    {total > 0 ? <progress value={completed} max={total} aria-label={t("Completed steps", "Завершённые шаги")} /> : <p className="si-caption">{t("No steps planned.", "План шагов не задан.")}</p>}</div>;
}
function AgentRow({ agent, open }: { agent: Agent; open: () => void }) {
  const { t } = useI18n();
  return <button className="si-agent-row" type="button" onClick={open}>
    <AgentFace decorative name={agent.name} status={agent.status} size={24} /><span><strong>{agent.name}</strong><small>{statusLabel(agent.status, t)}</small></span><ChevronRight size={14} />
  </button>;
}
function Swarm({ thread }: { thread: StudioThread | null }) {
  const { t } = useI18n();
  const { openTab } = useStudio();
  const [mode, setMode] = useState<(typeof modes)[number][0]>("overview");
  const attention = thread?.agents.filter(a => ["failed", "waiting", "stopped"].includes(a.status)) ?? [];
  const heading = t("Swarm Overview", "Обзор роя");
  return <section className="si-view" aria-label={heading}>
    <div className="si-kicker"><GitFork size={14} />{t("THREAD ATLAS", "КАРТА ТРЕДА")}</div><h2>{heading}</h2>
    <p className="si-lead">{t("Local thread snapshot, not live infrastructure monitoring. Remote swarm control is unavailable.", "Здесь показан снимок локального треда, а не состояние инфраструктуры в реальном времени. Управление удалённым роем недоступно.")}</p>
    {!thread ? <NoThread /> : <>
      <div className="si-segments" role="group" aria-label={t("Swarm view", "Вид обзора роя")}>{modes.map(([id, en, ru]) =>
        <button type="button" key={id} aria-pressed={mode === id} onClick={() => setMode(id)}>{t(en, ru)}</button>)}</div>
      {mode === "overview" && <>
        <div className="si-feature"><span className="si-kicker">{t("THREAD SNAPSHOT", "СНИМОК ТРЕДА")}</span><h3>{thread.title}</h3><p>{t("Messages", "Сообщения")}: {thread.messages.length} · {t("Participants", "Участники")}: {thread.agents.length}</p><Progress thread={thread} /></div>
        <div className="si-section-head"><CircleAlert size={15} /><h3>{t("Attention", "Требуют внимания")}</h3><span className="si-count">{attention.length}</span></div>
        {attention.length ? <ul className="si-attention">{attention.map(a => <li key={a.name}><span>{a.name}</span>{statusLabel(a.status, t)}</li>)}</ul> : <p className="si-caption">{t("No participants are waiting, stopped or reporting an error.", "Нет участников, которые ожидают, остановлены или завершили работу с ошибкой.")}</p>}
        <div className="si-section-head"><SquareStack size={15} /><h3>{t("Workstreams", "Направления работы")}</h3></div>
        {thread.agents.map(agent => <AgentRow key={agent.name} agent={agent} open={() => openTab(`agent:${agent.name}`)} />)}
        {!thread.agents.length && <p className="si-caption">{t("No participants in this snapshot.", "В снимке нет участников.")}</p>}
      </>}
      {mode === "graph" && <HiveGraph key={thread.id} thread={thread} />}
      {mode === "kanban" && <><p className="si-caption">{t("Participants are grouped by status. Stopped participants stay in Waiting; failures go to Review.", "Участники сгруппированы по статусам. Остановленные остаются в колонке «Ожидание», а завершившие работу с ошибкой попадают в колонку «На проверке».")}</p>
        <div className="si-kanban" tabIndex={0} aria-label={t("Kanban columns", "Колонки канбана")}>{columns.map(({ id, labels, statuses }) => {
          const cards = thread.agents.filter(a => (statuses as readonly string[]).includes(a.status));
          const name = t(...labels);
          return <section className="si-lane" key={id} aria-label={name}><header><h3>{name}</h3><span>{cards.length}</span></header>
            {cards.map(agent => <AgentRow key={agent.name} agent={agent} open={() => openTab(`agent:${agent.name}`)} />)}
            {!cards.length && <p className="si-placeholder">{t("Empty", "Пусто")}</p>}</section>;
        })}</div></>}
    </>}
  </section>;
}

function LocalPlan({ thread }: { thread: StudioThread | null }) {
  const { openTab } = useStudio();
  const { t } = useI18n();
  return <section className="si-view" aria-label={t("Thread plan", "План треда")}><div className="si-kicker"><ClipboardList size={14} />{t("THREAD PLAN", "ПЛАН ТРЕДА")}</div><h2>{t("Plan", "План")}</h2>
    {!thread ? <NoThread /> : <><p className="si-lead">{thread.title}</p><Progress thread={thread} />
      <div className="si-section-head"><h3>{t("Plan participants", "Участники плана")}</h3><span className="si-count">{thread.agents.length}</span></div>
      {thread.agents.map(agent => <AgentRow key={agent.name} agent={agent} open={() => openTab(`agent:${agent.name}`)} />)}
      {!thread.agents.length && <p className="si-caption">{t("No participant details available.", "Нет сведений об участниках.")}</p>}
      <button type="button" className="si-button si-link" onClick={() => openTab("swarm")}>{t("View thread overview", "К обзору треда")} <ArrowUpRight size={14} /></button>
    </>}
  </section>;
}

function LocalAgent({ thread, name }: { thread: StudioThread | null; name: string }) {
  const { t } = useI18n();
  const { submit } = useStudio();
  const [filter, setFilter] = useState<(typeof filters)[number][0]>("all");
  const [note, setNote] = useParticipantNote(thread?.id,name);
  const [limit, setLimit] = useState(30);
  const agent = thread?.agents.find(a => a.name === name);
  const messages = thread?.messages.filter(m => m.agent === name && (filter === "all" || m.role === filter)) ?? [];
  const message = note.trim() && `${name} — ${note.trim()}`;
  const tooLong = message.length > 20000;
  const validation = useId();
  return <section className="si-view" aria-label={t("Local participant", "Локальный участник")}><div className="si-kicker"><Activity size={14} />{t("PARTICIPANT", "УЧАСТНИК")}</div>
    <div className="si-agent-title"><AgentFace decorative name={name} status={agent?.status} size={36} /><div><h2>{name}</h2><small>{agent ? statusLabel(agent.status, t) : t("Not in this snapshot", "Нет в снимке")}</small></div></div>
    {!thread ? <NoThread /> : !agent ? <p className="si-caption">{t("This participant is not in this thread.", "Этого участника нет в треде.")}</p> : <>
      <p className="si-lead">{t("Only messages attributed to this participant in the local thread are shown.", "Показаны только сообщения локального треда, автором которых указан этот участник.")}</p>
      <div className="si-segments" role="group" aria-label={t("Message filter", "Фильтр сообщений")}>{filters.map(([id, en, ru]) => <button key={id} type="button" aria-pressed={filter === id} onClick={() => setFilter(id)}>{t(en, ru)}</button>)}</div>
      {messages.length > limit && <button type="button" className="si-more" onClick={() => setLimit(n => n + 30)}>{t("Show earlier messages", "Показать предыдущие сообщения")} · {limit} / {messages.length}</button>}
      <ol className="si-events" aria-label={t("Local thread messages", "Сообщения локального треда")}>{messages.slice(-limit).map(m => <li key={m.id}><div><small>{roleName(m.role, t)}</small><p>{m.text}</p></div></li>)}</ol>
      {!messages.length && <p className="si-caption">{t("No messages of this type.", "Сообщений этого типа нет.")}</p>}
      <form className="si-note si-agent-note" onSubmit={e => { e.preventDefault(); if (message && !tooLong) { submit(message); setNote(""); } }}>
        <label><span className="si-row"><NotebookPen size={14} />{t("Local thread note", "Заметка в локальный тред")}</span><textarea value={note} aria-invalid={tooLong || undefined} aria-describedby={tooLong ? validation : undefined} onChange={e => setNote(e.target.value)} placeholder={t("What needs clarification?", "Что стоит уточнить?")} /></label>
        {tooLong && <p className="si-error" id={validation} role="status">{t("The note, including the participant name, must fit within 20,000 characters.", "Заметка вместе с именем участника не должна превышать 20 000 символов.")}</p>}
        <button className="si-button" type="submit" disabled={!message || tooLong}>{t("Add note", "Добавить заметку")}</button>
      </form>
    </>}
  </section>;
}

function Nodes() {
  const { t } = useI18n();
  const { info, native } = useStudio();
  const [inspected, setInspected] = useState(false);
  const diagnosis = !info ? t("No app.info snapshot. Diagnostics are unavailable.", "Нет снимка app.info. Диагностика недоступна.") : info.profile === "configured"
    ? t("The local profile is configured. Node availability has not been checked.", "Локальный профиль задан. Доступность узлов не проверялась.")
    : info.profile === "missing" ? t("The local profile is not configured.", "Локальный профиль не задан.") : t("The profile status is unknown.", "Состояние профиля неизвестно.");
  const heading = t("Nodes & Doctor", "Узлы и диагностика"), noData = t("No data", "Нет данных");
  return <section className="si-view" aria-label={heading}><div className="si-kicker"><Monitor size={14} />{t("LOCAL RUNTIME", "ЛОКАЛЬНАЯ СРЕДА")}</div><h2>{heading}</h2>
    <p className="si-lead">{t("Application information only. Remote node status is unavailable here.", "Здесь доступны только сведения о приложении. Состояние удалённых узлов не отображается.")}</p>
    <div className="si-feature"><div className="si-row"><Monitor size={19} /><h3>{t("Local environment", "Локальное окружение")}</h3><span className="si-badge si-push">{t("Read-only", "Только чтение")}</span></div>
      <dl className="si-facts"><div><dt>{t("Interface", "Интерфейс")}</dt><dd>{native ? t("Desktop", "Приложение") : t("Browser", "Браузер")}</dd></div>
        <div><dt>{t("Version", "Версия")}</dt><dd>{info?.version || noData}</dd></div><div><dt>{t("Platform", "Платформа")}</dt><dd>{info?.platform || noData}</dd></div>
        <div><dt>{t("Profile", "Профиль")}</dt><dd>{info?.profile === "configured" ? t("Configured", "Задан") : info?.profile === "missing" ? t("Not configured", "Не задан") : noData}</dd></div></dl>
    </div>
    <div className="si-section-head"><ScanLine size={16} /><h3>{t("Doctor", "Диагностика")}</h3></div>
    <p className="si-caption">{t("Reads the existing app.info snapshot. No network probes or commands are run.", "Проверяются поля уже полученного снимка app.info. Сетевые проверки и команды не запускаются.")}</p>
    <button type="button" className="si-button" onClick={() => setInspected(true)}><ScanLine size={15} />{t("Local diagnostics", "Локальная диагностика")}</button>
    {inspected && <p className="si-diagnostic" role="status">{info?.profile === "configured" ? <CircleCheck size={16} /> : <CircleAlert size={16} />}{diagnosis}</p>}
  </section>;
}

export default function RightTabbedPane() {
  const { t } = useI18n();
  const { tabs, tab, closeTab, openTab, hidePane, thread } = useStudio();
  const prefix = useId();
  const buttons = useRef(new Map<TabId, HTMLButtonElement>());
  useLayoutEffect(() => {
    // Selecting a participant opens its tab from the panel body. Unlike a
    // focused tab, that new group (including its Close button) won't auto-scroll.
    if (tab) buttons.current.get(tab)?.parentElement?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }, [tab, t]);
  if (!tab || !tabs.includes(tab)) return null;
  function navigate(e: KeyboardEvent<HTMLButtonElement>, id: TabId) {
    const i = tabs.indexOf(id);
    const next = e.key === "ArrowRight" ? (i + 1) % tabs.length : e.key === "ArrowLeft" ? (i + tabs.length - 1) % tabs.length : e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : null;
    if (next !== null) { e.preventDefault(); const target = tabs[next]!; openTab(target); buttons.current.get(target)?.focus(); }
    if (e.key === "Delete") {
      e.preventDefault(); closeTab(id);
      const remaining = id === tab ? tabs.filter(other => other !== id).at(-1) : tab;
      if (remaining) buttons.current.get(remaining)?.focus();
    }
  }
  const hideLabel = t("Hide inspector", "Скрыть инспектор");
  const reviewLabel = t("Conversation materials", "Материалы разговора");
  return <aside className="si-pane" aria-label={t("Studio inspector", "Инспектор студии")}>
    <header className="si-tabs-head"><div className="si-tabs" role="tablist" aria-label={t("Inspector tabs", "Вкладки инспектора")}>{tabs.map((id, i) => {
      const name = tabName(id, t), active = tab === id;
      const Icon = id === "diff" ? FileDiff : id === "swarm" ? GitFork : id === "nodes" ? Monitor : id === "review" ? Layers : ListChecks;
      return <div className={`si-tab-group${active ? " si-active" : ""}`} key={id} role="presentation">
        <button type="button" role="tab" tabIndex={active ? 0 : -1} id={`${prefix}-tab-${i}`} aria-controls={active ? `${prefix}-content` : undefined} aria-selected={active} title={name}
          ref={el => { if (el) buttons.current.set(id, el); else buttons.current.delete(id); }} onClick={() => openTab(id)} onKeyDown={e => navigate(e, id)}>
          {id.startsWith("agent:") ? <AgentFace decorative name={name} size={16} /> : <Icon size={14} />}<span>{name}</span>
        </button><button className="si-tab-close" type="button" aria-label={t(`Close ${name}`, `Закрыть вкладку «${name}»`)} onClick={() => closeTab(id)}><X size={12} /></button>
      </div>;
    })}</div>{thread && thread.messages.length > 0 && <span className="si-context-count" title={t(`Context: ${chatCount(t, thread.messages.length)} in this thread`, `В контексте треда: ${chatCount(t, thread.messages.length)}`)}><Icon name="layers" size={13} />{chatCount(t, thread.messages.length)}</span>}<button type="button" className="si-icon" title={reviewLabel} aria-label={reviewLabel} aria-pressed={tab === "review"} onClick={() => openTab("review")}><Layers size={16} /></button><button type="button" className="si-icon" title={hideLabel} aria-label={hideLabel} onClick={() => hidePane()}><PanelRightClose size={17} /></button></header>
    <div className="si-scroll" role="tabpanel" id={`${prefix}-content`} aria-labelledby={`${prefix}-tab-${tabs.indexOf(tab)}`} tabIndex={0}>
      {tab === "diff" ? <Suspense fallback={<p role="status">{t("Loading diff…", "Загрузка изменений…")}</p>}><StudioDiffViewer /></Suspense> : tab === "nodes" ? <Nodes /> : tab === "swarm" ? <Swarm key={thread?.id} thread={thread} /> : tab === "plan" ? <LocalPlan thread={thread} /> : tab === "review" ? <Suspense fallback={<p role="status">{t("Loading materials…", "Загрузка материалов…")}</p>}><ConversationTabsPanel /></Suspense> : <LocalAgent key={`${thread?.id}:${tab}`} thread={thread} name={tab.slice(6)} />}
    </div>
  </aside>;
}
