import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { ArrowDown, ArrowUp, Command, CornerDownLeft, Folder, FolderPlus, GitCompareArrows, Layers, ListChecks, MessageSquare, MessageSquarePlus, Network, PanelRight, Search, Settings, X, type LucideIcon } from "lucide-react";
import { useStudio } from "../studio";
import { useOptionalCycle } from "../cycle/store";
import { useI18n } from "../i18n";
import { useQualityShift } from "../quality/useQualityShift";

type Entry = { id: string; label: string; hint: string; group: string; icon: LucideIcon; run: () => void; keywords?: string };

function isImeKey(event: KeyboardEvent) {
  // Some IMEs clear isComposing before delivering the key that commits a candidate.
  return event.isComposing || event.keyCode === 229;
}

/** Deliberately not derived from operations, the native bridge, or a catalog. */
export default function CommandPalette({ onNavigate }: { onNavigate?: (revealCanvas: boolean) => void }) {
  const s = useStudio(), { t } = useI18n(), quality = useQualityShift(), cycle = useOptionalCycle();
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const uid = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  const viewport = useRef<HTMLDivElement>(null);
  type Pair = [string, string];
  function action(id: string, label: Pair, hint: Pair | string, icon: LucideIcon, run: () => void, aliases = ""): Entry {
    return { id, label: t(...label), hint: typeof hint === "string" ? hint : t(...hint), icon, run, group: t("Actions", "Действия"),
      keywords: [...label, ...(typeof hint === "string" ? [hint] : hint), "actions действия", aliases].join(" ") };
  }
  const actions = [
    action("new", ["New thread", "Новый тред"], "Ctrl+N", MessageSquarePlus, s.newThread, "task задача чат"),
    action("folder", ["Choose folder", "Выбрать папку"], ["Project", "Проект"], FolderPlus, () => void s.chooseFolder(), "workspace папка"),
    action("settings", ["Settings", "Настройки"], ["Preferences", "Параметры"], Settings, () => s.openSettings("general"), "appearance theme font language тема шрифт язык settings.general"),
    action("settings.subagents", ["Settings: Subagents", "Настройки: Субагенты"], ["settings.subagents", "settings.subagents"], Settings, () => s.openSettings("settings.subagents"), "roles subagents субагенты"),
    action("settings.mcp", ["Settings: MCP", "Настройки: MCP"], ["settings.mcp", "settings.mcp"], Settings, () => s.openSettings("settings.mcp"), "mcp network"),
    action("cycle.start", ["New task", "Новая задача"], ["Focus composer", "К полю ввода"], ListChecks, () => {
      s.newThread();
      queueMicrotask(() => document.querySelector<HTMLTextAreaElement>(".hc-composer textarea")?.focus());
    }, "cycle start задача цикл"),
    action("cycle.stopAll", ["Global stop", "Стоп всех циклов"], ["Stop all", "Стоп всех"], ListChecks, () => void cycle?.stopAllCycles(), "global stop цикл стоп"),
    action("inspector", ["Toggle inspector", "Переключить инспектор"], "Ctrl+J", PanelRight, s.togglePane, "panel панель"),
    action("review", ["Conversation materials", "Материалы разговора"], ["Materials", "Материалы"], Layers, () => s.openTab("review"), "files commits planner terminal browser usage project tasklist обзор вкладки"),
    action("nodes", ["Nodes and diagnostics", "Узлы и диагностика"], ["Nodes", "Узлы"], Network, () => s.openTab("nodes"), "doctor"),
    action("plan", ["Thread plan", "План треда"], ["Plan", "План"], ListChecks, () => s.openTab("plan")),
    action("quality", ["Local QA review", "Локальная QA-проверка"], ["Studio", "Studio"], ListChecks, quality.revealReview, "work for 3 hours работай 3 часа"),
  ];
  if (!s.native || s.folderId) actions.push(action("preview", s.native ? ["Preview diff", "Предпросмотр изменений"] : ["Example diff", "Пример изменений"], s.native ? ["Preview", "Предпросмотр"] : ["Demo", "Пример"], GitCompareArrows, () => void s.preview(), "изменения"));
  const entries: Entry[] = [...actions,
    ...s.folders.map(f => ({ id: `folder:${f.id}`, label: f.name, hint: t("Folder", "Папка"), group: t("Projects", "Проекты"), keywords: "folder projects папка проекты", icon: Folder, run: () => s.selectFolder(f.id) })),
    ...s.threads.map(thread => ({ id: `thread:${thread.id}`, label: thread.title, hint: t("Thread", "Тред"), group: t("Threads", "Треды"), keywords: "threads треды", icon: MessageSquare, run: () => s.selectThread(thread.id) })),
  ];
  const words = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const results = words.length ? entries.filter(e => {
    const text = `${e.label} ${e.hint} ${e.group} ${e.keywords ?? ""}`.toLocaleLowerCase();
    return words.every(w => text.includes(w));
  }) : entries;
  const active = Math.max(0, Math.min(index, results.length - 1));
  const selected = results[active];
  useLayoutEffect(() => {
    const dialog = dialogRef.current!;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.open = true;
    search.current?.focus({ preventScroll: true });
    return () => {
      if (typeof dialog.close === "function") dialog.close();
      else dialog.open = false;
      if (opener?.isConnected) opener.focus({ preventScroll: true });
    };
  }, []);
  useEffect(() => {
    viewport.current?.querySelector('[aria-selected="true"]')?.scrollIntoView?.({ block: "nearest" });
  }, [active, query]);
  function pick(entry?: Entry) {
    if (!entry) return;
    s.setPalette(false);
    entry.run();
    // Keep a narrow drawer's Settings launcher mounted for focus restoration.
    if (entry.id !== "settings") onNavigate?.(entry.id === "quality");
  }
  return <dialog className="st-palette" data-escape-owner="command-palette" aria-label={t("Command Palette", "Палитра команд")} aria-modal="true" ref={dialogRef}
    onCancel={e => { e.preventDefault(); s.setPalette(false); }}
    onClick={e => { if (e.target === e.currentTarget) s.setPalette(false); }}
    onKeyDown={e => {
      if (isImeKey(e.nativeEvent)) return;
      const key = e.key.toLowerCase();
      if (key === "escape") { e.preventDefault(); e.stopPropagation(); s.setPalette(false); return; }
      if (key === "tab" && ((e.shiftKey && document.activeElement === search.current) || (!e.shiftKey && document.activeElement === close.current))) {
        e.preventDefault(); (e.shiftKey ? close.current : search.current)?.focus();
      }
    }}>
    <div className="st-palette-body">
      <header className="st-palette-header"><Search aria-hidden="true" /><input ref={search} role="combobox" aria-autocomplete="list" aria-expanded="true" aria-label={t("Search commands, projects and threads", "Поиск команд, проектов и тредов")} aria-controls={`${uid}-results`} aria-activedescendant={selected ? `${uid}-result-${active}` : undefined}
        autoComplete="off" spellCheck={false} placeholder={t("Find an action, project or thread…", "Найти действие, проект или тред…")} value={query} onChange={e => { setQuery(e.target.value); setIndex(0); }}
        onKeyDown={e => {
          if (isImeKey(e.nativeEvent) || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return;
          const key = e.key.toLowerCase();
          if (key === "enter") { e.preventDefault(); pick(selected); return; }
          if (!results.length) return;
          if (key === "arrowdown" || key === "arrowup" || key === "home" || key === "end") {
            e.preventDefault();
            setIndex(key === "home" ? 0 : key === "end" ? results.length - 1 : (active + (key === "arrowdown" ? 1 : -1) + results.length) % results.length);
          }
        }} /><button ref={close} className="st-icon" aria-label={t("Close palette", "Закрыть палитру")} title={t("Close (Esc)", "Закрыть (Esc)")} onClick={() => s.setPalette(false)}><X /></button></header>
      <div className="st-palette-results" id={`${uid}-results`} role="listbox" aria-label={t("Search results", "Результаты поиска")} ref={viewport}>
        {results.map((e, i) => <div role="presentation" key={e.id}>
          {results[i - 1]?.group !== e.group && <div className="st-palette-group" aria-hidden="true">{e.group}</div>}
          <button type="button" id={`${uid}-result-${i}`} role="option" aria-selected={i === active} tabIndex={-1} onMouseDown={event => event.preventDefault()} onClick={() => pick(e)} className="st-result">
            <e.icon aria-hidden="true" /><span className="st-result-name">{e.label}</span><small>{e.hint}</small>
          </button>
        </div>)}
      </div>
      {!results.length && <p className="st-no-results" role="status">{t("No results found", "Ничего не найдено")}</p>}
      <footer className="st-palette-footer"><span><Command />{t("Command Palette", "Палитра команд")}</span><span><ArrowUp /><ArrowDown />{t("Select", "Выбрать")}</span><span><CornerDownLeft />{t("Open", "Открыть")}</span></footer>
    </div>
  </dialog>;
}
