import { useEffect, useRef, useState, type ReactNode } from "react";
import { ArrowLeft, ArrowRight, Command, Folder, FolderMinus, FolderOpen, FolderPlus, Layers, MessageSquare, MessageSquarePlus, Monitor, Network, PanelLeftClose, Pin, PinOff, Search, Settings, Square, X } from "lucide-react";
import { useI18n } from "../i18n";
import { useStudio } from "../studio";
import AgentFace from "../components/AgentFace";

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
  const label = task.running ? t(`${task.title} · In progress`, `${task.title} · В работе`) : task.title;
  const pinLabel = pinned ? t("Unpin", "Открепить") : t("Pin", "Закрепить");
  return <div className="st-item st-thread" data-current={selected || undefined}>
    <button className="st-item-main" aria-label={label} aria-description={updated.full} aria-current={selected ? "page" : undefined} title={[label, updated.full].filter(Boolean).join(" · ")} onClick={select}>
      {agent ? <AgentFace name={agent.name} status={agent.status} size={16} decorative />
        : pinned ? <Pin /> : <MessageSquare />}
      <span className="st-truncate">{task.title}</span><span className="st-time" aria-hidden="true">{updated.short}</span>
    </button>
    <div className="st-row-tools">
      <button className="st-item-tool" title={pinLabel} aria-label={t(`${pinLabel} “${task.title}”`, `${pinLabel} «${task.title}»`)} onClick={pin}>{pinned ? <PinOff /> : <Pin />}</button>
      {task.running && <button className="st-item-tool" title={t("Request stop", "Запросить остановку")} aria-label={t(`Request stop for “${task.title}”`, `Запросить остановку треда «${task.title}»`)} onClick={stop}><Square /></button>}
    </div>
  </div>;
}

export default function LeftSidebar({ onToggle, onNavigate, presetsGroup }: { onToggle: () => void; onNavigate: () => void; presetsGroup?: ReactNode }) {
  const s = useStudio(), { t } = useI18n();
  const [search, setSearch] = useState(false);
  const [query, setQuery] = useState("");
  const [now, setNow] = useState(Date.now);
  const searchRef = useRef<HTMLInputElement>(null);
  const searchToggle = useRef<HTMLButtonElement>(null);
  useEffect(() => { if (search) searchRef.current?.focus(); }, [search]);
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 60000);
    return () => window.clearInterval(id);
  }, []);
  const visible = s.threads.filter(thread => (!s.folderId || thread.folderId === s.folderId) && thread.title.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()))
    .sort((a, b) => b.updated - a.updated);
  const groups = [{ id: "pinned", label: t("Pinned", "Закреплённые"), threads: visible.filter(thread => s.pinned.includes(thread.id)) }, { id: "recent", label: t("Recent", "Недавние"), threads: visible.filter(thread => !s.pinned.includes(thread.id)) }];
  const navigate = (action: () => void) => { action(); onNavigate(); };
  function stopSearch() { setSearch(false); setQuery(""); searchToggle.current?.focus(); }
  const choose = t("Choose folder", "Выбрать папку"), searchLabel = t("Search threads", "Поиск тредов"), settings = t("Settings", "Настройки");

  return <aside className="st-sidebar" aria-label={t("Navigation", "Навигация")}>
    <header className="st-sidebar-header">
      <div className="st-wordmark"><span aria-hidden="true" className="st-mark">S</span>Sqwidix</div>
      <div className="st-header-tools">
        <button className="st-icon" type="button" aria-label={t("Back", "Назад")} title={t("Back", "Назад")} disabled={!s.canBack} onClick={() => navigate(s.goBack)}><ArrowLeft /></button>
        <button className="st-icon" type="button" aria-label={t("Forward", "Вперёд")} title={t("Forward", "Вперёд")} disabled={!s.canForward} onClick={() => navigate(s.goForward)}><ArrowRight /></button>
        <button className="st-icon" type="button" aria-label={t("Hide navigation", "Скрыть навигацию")} title={t("Hide navigation (Ctrl+B)", "Скрыть навигацию (Ctrl+B)")} onClick={onToggle}><PanelLeftClose /></button>
      </div>
    </header>
    <nav className="st-actions" aria-label={t("Workspace", "Рабочая область")}>
      <button className="st-action" onClick={() => navigate(s.newThread)}><MessageSquarePlus /><span>{t("New thread", "Новый тред")}</span><kbd>Ctrl+N</kbd></button>
      <button className="st-action" onClick={() => navigate(() => s.openTab("review"))}><Layers /><span>{t("Conversation materials", "Материалы разговора")}</span></button>
      <button className="st-action" onClick={() => navigate(() => s.openTab("nodes"))}><Network /><span>{t("Nodes and diagnostics", "Узлы и диагностика")}</span></button>
      <button className="st-action" onClick={() => s.setPalette(true)}><Command /><span>{t("Command Palette", "Палитра команд")}</span><kbd>Ctrl+K</kbd></button>
    </nav>
    <div className="st-sidebar-scroll">
      {presetsGroup}
      <section aria-label={t("Projects", "Проекты")} className="st-section">
        <header className="st-section-header"><h2>{t("Projects", "Проекты")}</h2>{s.folders.length > 0 && <button className="st-icon" title={choose} aria-label={choose} onClick={() => void s.chooseFolder()}><FolderPlus /></button>}</header>
        {s.folders.length === 0 && <button className="st-add-folder" onClick={() => void s.chooseFolder()}><FolderPlus />{choose}</button>}
        {s.folders.map(f => { const forget = t(`Unlink folder “${f.name}”`, `Отвязать папку «${f.name}»`); return <div className="st-item st-project" key={f.id} data-current={s.folderId === f.id || undefined}>
          <button className="st-item-main" aria-label={f.name} aria-pressed={s.folderId === f.id} title={f.name} onClick={() => s.selectFolder(f.id)}>
            {s.folderId === f.id ? <FolderOpen /> : <Folder />}<span className="st-truncate">{f.name}</span>
          </button>
          <button className="st-item-tool" title={forget} aria-label={forget} onClick={() => s.forgetFolder(f.id)}><FolderMinus /></button>
        </div>; })}
      </section>
      <section aria-label={t("Threads", "Треды")} className="st-section">
        <header className="st-section-header"><h2>{t("Threads", "Треды")}</h2><button ref={searchToggle} className="st-icon" aria-label={searchLabel} title={searchLabel} aria-expanded={search} onClick={() => search ? stopSearch() : setSearch(true)}><Search /></button></header>
        {search && <div className="st-thread-search"><Search /><input ref={searchRef} type="search" aria-label={t("Filter threads", "Фильтр тредов")} placeholder={t("Find a thread…", "Найти тред…")} value={query} onChange={e => setQuery(e.target.value)} onKeyDown={e => { if (e.key.toLowerCase() === "escape") { e.preventDefault(); e.stopPropagation(); stopSearch(); } }} /><button className="st-icon" onClick={stopSearch} aria-label={t("Close search", "Закрыть поиск")}><X /></button></div>}
        {groups.filter(g => g.threads.length > 0).map(g => <div className="st-thread-group" key={g.id}>
          <h3>{g.label}</h3>
          {g.threads.map(thread => <ThreadRow key={thread.id} task={thread} selected={s.thread?.id === thread.id} pinned={s.pinned.includes(thread.id)} now={now}
            select={() => navigate(() => s.selectThread(thread.id))} pin={() => s.pinThread(thread.id)} stop={() => navigate(() => s.requestStopThread(thread.id))} />)}
        </div>)}
        {visible.length === 0 && <p className="st-empty-note">{query ? t("No threads found", "Треды не найдены") : t("No threads yet", "Пока нет тредов")}</p>}
      </section>
    </div>
    <footer className="st-sidebar-footer">
      <span className="st-device-icon" aria-hidden="true"><Monitor /></span>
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
      <button className="st-icon" aria-label={settings} title={settings} onClick={() => s.openSettings()}><Settings /></button>
    </footer>
  </aside>;
}
