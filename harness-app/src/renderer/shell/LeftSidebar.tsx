import { useEffect, useRef, useState, type ReactNode } from "react";
import { Folder, FolderMinus, FolderOpen, FolderPlus, MessageSquare, Pin, PinOff } from "lucide-react";
import { useI18n } from "../i18n";
import { useStudio } from "../studio";
import Icon from "../components/icons";
import { isTerminalCycle } from "../cycle/reducer";
import { useOptionalCycle } from "../cycle/store";

type Thread = ReturnType<typeof useStudio>["threads"][number];

function timeFormats(locale: string) {
  const compact = (unit: string) => new Intl.NumberFormat(locale, { style: "unit", unit, unitDisplay: "narrow" });
  return { minute: compact("minute"), hour: compact("hour"), day: compact("day"), relative: new Intl.RelativeTimeFormat(locale) };
}
const time = { en: timeFormats("en"), ru: timeFormats("ru") };
function age(updated: number, now: number, language: keyof typeof time) {
  const minutes = Math.max(0, Math.floor((now - updated) / 60000));
  if (!Number.isFinite(minutes)) return { short: "", full: "" };
  if (minutes === 0) { const label = language === "en" ? "now" : "сейчас"; return { short: label, full: label }; }
  const unit = minutes < 60 ? "minute" : minutes < 1440 ? "hour" : "day";
  const value = Math.floor(minutes / (unit === "minute" ? 1 : unit === "hour" ? 60 : 1440));
  return { short: time[language][unit].format(value), full: time[language].relative.format(-value, unit) };
}

function ThreadRow({ task, selected, pinned, now, select, pin, stop }: {
  task: Thread; selected: boolean; pinned: boolean; now: number; select: () => void; pin: () => void; stop: () => void;
}) {
  const { t, language } = useI18n();
  const agent = task.agents[0], updated = age(task.updated, now, language);
  const running = task.running;
  const label = running ? t(`${task.title} · In progress`, `${task.title} · В работе`) : task.title;
  const pinLabel = pinned ? t("Unpin", "Открепить") : t("Pin", "Закрепить");
  return <div className="st-item st-thread" data-current={selected || undefined}>
    <button className="st-item-main" aria-label={label} aria-description={updated.full} aria-current={selected ? "page" : undefined} title={[label, updated.full].filter(Boolean).join(" · ")} onClick={select}>
      {running ? <span className="sq-spin" aria-hidden="true" /> : agent ? <Icon name="pulse" size={14} /> : pinned ? <Pin /> : <MessageSquare />}
      <span className="st-truncate">{task.title}</span>
      <span className="st-time" aria-hidden="true">{updated.short}</span>
    </button>
    <div className="st-row-tools">
      <button className="st-item-tool" title={pinLabel} aria-label={t(`${pinLabel} “${task.title}”`, `${pinLabel} «${task.title}»`)} onClick={pin}>{pinned ? <PinOff /> : <Pin />}</button>
      {running && <button className="st-item-tool" title={t("Request stop", "Запросить остановку")} aria-label={t(`Request stop for “${task.title}”`, `Запросить остановку треда «${task.title}»`)} onClick={stop}><Icon name="stop" /></button>}
    </div>
  </div>;
}

export default function LeftSidebar({ onToggle, onNavigate, presetsGroup }: { onToggle: () => void; onNavigate: () => void; presetsGroup?: ReactNode }) {
  const s = useStudio(), { t } = useI18n();
  const cycle = useOptionalCycle();
  const [search, setSearch] = useState(false);
  const [query, setQuery] = useState("");
  const [now, setNow] = useState(Date.now);
  const [projectsOpen, setProjectsOpen] = useState(true);
  const [pinnedOpen, setPinnedOpen] = useState(true);
  const [readIds, setReadIds] = useState<Set<string>>(() => new Set());
  const searchRef = useRef<HTMLInputElement>(null);
  const searchToggle = useRef<HTMLButtonElement>(null);
  useEffect(() => { if (search) searchRef.current?.focus(); }, [search]);
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 60000);
    return () => window.clearInterval(id);
  }, []);
  const visible = s.threads.filter(thread => (!s.folderId || thread.folderId === s.folderId) && thread.title.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()))
    .sort((a, b) => b.updated - a.updated);
  const groups = [
    { id: "running", label: t("Running", "В работе"), threads: visible.filter(thread => thread.running) },
    { id: "unread", label: t("Unread", "Непрочитанные"), threads: visible.filter(thread => !thread.running && !s.pinned.includes(thread.id) && (thread as { unread?: boolean }).unread && !readIds.has(thread.id)) },
    { id: "pinned", label: t("Pinned", "Закреплённые"), threads: visible.filter(thread => !thread.running && s.pinned.includes(thread.id)) },
    { id: "recent", label: t("Recent", "Недавние"), threads: visible.filter(thread => !thread.running && !s.pinned.includes(thread.id) && !((thread as { unread?: boolean }).unread && !readIds.has(thread.id))) },
  ];
  const cycleRuns = cycle?.runs ?? [];
  const cycleForFolder = s.folderId ? cycleRuns.find(run => run.folderId === s.folderId && !isTerminalCycle(run.state)) ?? cycleRuns.find(run => run.folderId === s.folderId) ?? null : null;
  const waitingForCycle = Boolean(cycleForFolder && (cycleForFolder.pendingQuestions.length || cycleForFolder.pendingPermission || cycleForFolder.pendingPlan));
  const navigate = (action: () => void) => { action(); onNavigate(); };
  function stopSearch() { setSearch(false); setQuery(""); searchToggle.current?.focus(); }
  const choose = t("Choose folder", "Выбрать папку"), settings = t("Settings", "Настройки");

  return <aside className="st-sidebar" aria-label={t("Navigation", "Навигация")}>
    <header className="st-sidebar-header">
      <div className="st-wordmark"><span aria-hidden="true" className="st-mark">S</span>Sqwidix</div>
      <div className="st-header-tools">
        <button className="st-icon" type="button" aria-label={t("Back", "Назад")} title={t("Back", "Назад")} disabled={!s.canBack} onClick={() => navigate(s.goBack)}><Icon name="left" /></button>
        <button className="st-icon" type="button" aria-label={t("Forward", "Вперёд")} title={t("Forward", "Вперёд")} disabled={!s.canForward} onClick={() => navigate(s.goForward)}><Icon name="right" /></button>
        <button className="st-icon" type="button" aria-label={t("Hide navigation", "Скрыть навигацию")} title={t("Hide navigation (Ctrl+B)", "Открыть навигацию (Ctrl+B)")} onClick={onToggle}><Icon name="sidebar" /></button>
      </div>
    </header>
    <nav className="st-actions" aria-label={t("Workspace", "Рабочая область")}>
      <button className="st-action" onClick={() => navigate(s.newThread)}><Icon name="plus" /><span>{t("New thread", "Новый тред")}</span><kbd>Ctrl+N</kbd></button>
      <button className="st-action" onClick={() => navigate(() => s.openSettings("general"))}><Icon name="clock" /><span>{t("Automations", "Автоматизации")}</span></button>
      <button className="st-action" onClick={() => navigate(() => s.openSettings("skills"))}><Icon name="puzzle" /><span>{t("Plugins & skills", "Плагины и скиллы")}</span></button>
    </nav>
    <div className="st-sidebar-scroll">
      {presetsGroup}
      <section aria-label={t("Projects", "Проекты")} className="st-section">
        <header className="st-section-header">
          <button type="button" className="st-section-toggle" aria-expanded={projectsOpen} onClick={() => setProjectsOpen(v => !v)}>
            <h2>{t("Projects", "Проекты")}</h2>
          </button>
          <span className="st-header-tools">
            <button className="st-icon" title={t("Quick start in project", "Быстрый старт в проекте")} aria-label={t("Quick start in project", "Быстрый старт в проекте")} onClick={() => navigate(s.newThread)}><Icon name="plus" size={14} /></button>
            {s.folders.length > 0 && <button className="st-icon" title={choose} aria-label={choose} onClick={() => void s.chooseFolder()}><FolderPlus /></button>}
          </span>
        </header>
        {projectsOpen && s.folders.length === 0 && <button className="st-add-folder" onClick={() => void s.chooseFolder()}><FolderPlus />{choose}</button>}
        {projectsOpen && s.folders.map(f => {
          const forget = t(`Unlink folder “${f.name}”`, `Отвязать папку «${f.name}»`);
          const count = s.threads.filter(thread => thread.folderId === f.id).length;
          const projectCycle = cycleRuns.find(run => run.folderId === f.id && !isTerminalCycle(run.state)) ?? cycleRuns.find(run => run.folderId === f.id) ?? null;
          const waiting = Boolean(projectCycle && (projectCycle.pendingQuestions.length || projectCycle.pendingPermission || projectCycle.pendingPlan));
          const cycleLabel = projectCycle ? waiting ? t("Awaiting decision", "Ждёт решения") : !isTerminalCycle(projectCycle.state) ? t("Cycle running", "Цикл выполняется") : "" : "";
          return <div className="st-project-group" key={f.id}>
            <div className="st-item st-project" data-current={s.folderId === f.id || undefined}>
              <button className="st-item-main" aria-label={f.name} aria-pressed={s.folderId === f.id} title={t(`${f.name} · ${count} tasks`, `${f.name} · ${count} задач`)} onClick={() => s.selectFolder(f.id)}>
                {s.folderId === f.id ? <FolderOpen /> : <Folder />}<span className="st-truncate">{f.name}</span><span className="st-count">{count}</span>
              </button>
              <button className="st-item-tool" title={forget} aria-label={forget} onClick={() => s.forgetFolder(f.id)}><FolderMinus /></button>
            </div>
            {cycleLabel && <span className={`st-project-cycle${waiting ? " is-waiting" : ""}`} role="status">{cycleLabel}</span>}
          </div>;
        })}
      </section>
      <section aria-label={t("Tasks", "Задачи")} className="st-section">
        <header className="st-section-header"><h2>{t("Tasks", "Задачи")}</h2><button ref={searchToggle} className="st-icon" aria-label={t("Search tasks", "Поиск задач")} title={t("Search tasks", "Поиск задач")} aria-expanded={search} onClick={() => search ? stopSearch() : setSearch(true)}><Icon name="search" /></button></header>
        {cycleForFolder && <div className="st-cycle-row" role="status">
          {waitingForCycle ? <Icon name="clock" size={14} /> : <span className="sq-spin" aria-hidden="true" />}
          <span>{cycleForFolder.goal}</span>
          {waitingForCycle && <span className="st-waiting-badge">{t("Awaiting decision", "Ждёт решения")}</span>}
        </div>}
        {search && <div className="st-thread-search"><Icon name="search" /><input ref={searchRef} type="search" aria-label={t("Filter tasks", "Фильтр задач")} placeholder={t("Find a task…", "Найти задачу…")} value={query} onChange={e => setQuery(e.target.value)} onKeyDown={e => { if (e.key.toLowerCase() === "escape") { e.preventDefault(); e.stopPropagation(); stopSearch(); } }} /><button className="st-icon" onClick={stopSearch} aria-label={t("Close search", "Закрыть поиск")}><Icon name="x" /></button></div>}
        {groups.filter(g => g.threads.length > 0).map(g => (
          <div className="st-thread-group" key={g.id}>
            {g.id === "pinned" ? (
              <button type="button" className="st-section-toggle" aria-expanded={pinnedOpen} onClick={() => setPinnedOpen(v => !v)}>
                <h3>{g.label}</h3>
              </button>
            ) : g.id === "unread" ? (
              <div className="st-section-header">
                <h3>{g.label}</h3>
                <button type="button" className="st-icon" title={t("Mark all read", "Отметить все прочитанными")} aria-label={t("Mark all read", "Отметить все прочитанными")} onClick={() => setReadIds(new Set(g.threads.map(th => th.id)))}><Icon name="check" size={12} /></button>
              </div>
            ) : (
              <h3>{g.label}</h3>
            )}
            {(g.id !== "pinned" || pinnedOpen) && g.threads.map(thread => <ThreadRow key={thread.id} task={thread} selected={s.thread?.id === thread.id} pinned={s.pinned.includes(thread.id)} now={now}
              select={() => navigate(() => s.selectThread(thread.id))} pin={() => s.pinThread(thread.id)} stop={() => navigate(() => s.requestStopThread(thread.id))} />)}
          </div>
        ))}
        {visible.length === 0 && !cycleForFolder && <p className="st-empty-note">{query ? t("No tasks found", "Задачи не найдены") : t("No tasks yet", "Задач пока нет")}</p>}
      </section>
    </div>
    <footer className="st-sidebar-footer">
      <span className="st-device-icon" aria-hidden="true"><Icon name={s.backends && s.backends.activeBackendId !== "local" ? "server" : "layers"} size={14} /></span>
      <div className="st-device">
        {s.backends && s.backends.activeBackendId !== "local" ? (
          <>
            <strong>{s.backends.activeBackend.label}</strong>
            <span><i data-status="remote" />{s.backends.activeBackend.url}</span>
          </>
        ) : (
          <>
            <strong>{s.native ? t("Desktop app", "Приложение для ПК") : t("Local mode", "Локальный режим")}</strong>
            <span><i data-status="local" />{s.native ? t("Local workspace", "Локальная рабочая среда") : t("Demo workspace", "Демонстрационная среда")}</span>
          </>
        )}
      </div>
      <button className="st-icon" aria-label={settings} title={settings} onClick={() => s.openSettings()}><Icon name="gear" /></button>
    </footer>
  </aside>;
}
