// Settings as a window mode (W046-14, mock-ups `subagents`/`editor`): «← Назад к работе», search, groups
// «Основное / Агент / Данные», one row style «title + description ⟷ control». Lazy chunk of the shell.
import { useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type KeyboardEvent, type ReactNode } from "react";
import { useI18n, useMessage, type MessageKey } from "../i18n";
import { useStudio } from "../studio";
import AppearanceSection from "./AppearanceSection";
import BackendSwitcher from "./BackendSwitcher";
import CommandsSection from "./CommandsSection";
import DataMemorySection from "./DataMemorySection";
import GeneralSection from "./GeneralSection";
import HooksSection from "./HooksSection";
import IntelCatalogSection from "./IntelCatalogSection";
import KeysSection from "./KeysSection";
import McpSection from "./McpSection";
import ModelsPolicySection from "./ModelsPolicySection";
import PresetsSection from "./PresetsSection";
import SkillsSection from "./SkillsSection";
import SubagentsSection from "./SubagentsSection";
import UsageBudgetSection from "./UsageBudgetSection";
import { Icon, type IconName } from "./ui/icons";
import { SquidAvatar } from "./ui/SquidAvatar";
import "../styles/settings.css";
import "./ui/sx-tokens.css";
import "./ui/controls.css";
import "./settings-mode.css";

export type SectionId =
  | "general" | "appearance" | "model" | "keys"
  | "access" | "memory" | "subagents" | "skills" | "mcp" | "hooks"
  | "presets" | "usage" | "diagnostics";

type Group = "basics" | "agent" | "data";
type TextPair = readonly [en: string, ru: string];
type Page = {
  id: SectionId;
  group: Group;
  icon: IconName | "squid";
  description: TextPair;
  /** Extra search words (both languages). */
  keywords: string;
  /** The section renders its own heading (subagents list/editor, presets). */
  ownHeader?: boolean;
};

const GROUPS: readonly Group[] = ["basics", "agent", "data"];

export const SETTINGS_PAGES: readonly Page[] = [
  { id: "general", group: "basics", icon: "gear", keywords: "folders projects backend resources папки проекты бэкенд ресурсы",
    description: ["Project folders, execution mode and desktop resources.", "Папки проектов, режим запуска и ресурсы приложения."] },
  { id: "appearance", group: "basics", icon: "layers", keywords: "theme language font тема язык шрифт",
    description: ["Interface language, theme and font sizes.", "Язык интерфейса, тема и размеры шрифтов."] },
  { id: "model", group: "basics", icon: "brain", keywords: "model provider key profile модель провайдер ключ профиль",
    description: ["Model connection and the default permission mode.", "Подключение модели и режим разрешений по умолчанию."] },
  { id: "keys", group: "basics", icon: "term", keywords: "keyboard shortcuts hotkeys сочетания горячие",
    description: ["Keyboard shortcuts of the studio.", "Сочетания клавиш студии."] },
  { id: "access", group: "agent", icon: "shield", keywords: "permissions approval plan sandbox разрешения подтверждение план",
    description: ["When the agent asks before editing and how plans are approved.", "Когда агент спрашивает перед правками и как утверждается план."] },
  { id: "memory", group: "agent", icon: "bookmark", keywords: "facts project memory факты память проекта",
    description: ["Quote-verified project facts the agent sees at the start of a turn.", "Подтверждённые цитатой факты проекта, которые агент видит в начале хода."] },
  { id: "subagents", group: "agent", icon: "squid", ownHeader: true, keywords: "roles templates helpers роли шаблоны помощники",
    description: ["Helper templates the agent starts for parts of a task.", "Шаблоны помощников, которых агент запускает для частей задачи."] },
  { id: "skills", group: "agent", icon: "puzzle", keywords: "skill trust sha256 скилл доверие плагины plugins",
    description: ["SKILL.md index and local sha256 trust.", "Индекс SKILL.md и локальное доверие по sha256."] },
  { id: "mcp", group: "agent", icon: "net", keywords: "mcp servers network серверы сеть",
    description: ["Model Context Protocol servers: denied by default, probes only through the network gate.", "Серверы MCP: по умолчанию запрещены, проверка — только через сетевой шлюз."] },
  { id: "hooks", group: "agent", icon: "cmd", keywords: "hooks commands slash хуки команды",
    description: ["Lifecycle hooks with sha256 trust and project slash commands.", "Хуки жизненного цикла с доверием sha256 и slash-команды проекта."] },
  { id: "presets", group: "data", icon: "bookmark", ownHeader: true, keywords: "presets context save apply пресеты контекст сохранить применить",
    description: ["Saved task contexts.", "Сохранённые контексты задач."] },
  { id: "usage", group: "data", icon: "clock", keywords: "usage tokens cost statistics использование токены стоимость",
    description: ["Conversation activity, tokens, cost tracking and limits.", "Активность диалогов, токены, учёт стоимости и лимиты."] },
  { id: "diagnostics", group: "data", icon: "pulse", keywords: "nodes diagnostics bundle version узлы диагностика пакет версия",
    description: ["Redacted diagnostics bundle and local environment facts.", "Очищенный пакет диагностики и сведения о локальной среде."] },
];

/** Pages whose content is scoped by the active backend (flags, automations, LLM scope, MCP servers). */
const BACKEND_PAGES: ReadonlySet<SectionId> = new Set<SectionId>(["general", "model", "mcp"]);

const LEGACY_MAP: Record<string, SectionId> = {
  workspaces: "general", resources: "general", models: "model", plan: "access", approvals: "access",
  commands: "hooks", data: "memory", "data-memory": "memory", nodes: "diagnostics", intel: "diagnostics", catalog: "diagnostics",
};

export function resolveSettingsSection(raw: string | null): SectionId {
  if (!raw) return "general";
  const cleaned = raw.startsWith("settings.") ? raw.slice("settings.".length) : raw;
  const direct = SETTINGS_PAGES.find((p) => p.id === cleaned);
  if (direct) return direct.id;
  return LEGACY_MAP[cleaned] ?? "general";
}

const pageKey = (id: SectionId) => `settings.page.${id}` as MessageKey;
const groupKey = (g: Group) => `settings.group.${g}` as MessageKey;

const narrowNavigation = "(max-width: 540px)";
function watchNavigationWidth(onChange: () => void) {
  const query = window.matchMedia?.(narrowNavigation);
  query?.addEventListener("change", onChange);
  return () => query?.removeEventListener("change", onChange);
}
const isNarrowNavigation = () => window.matchMedia?.(narrowNavigation).matches ?? false;

function SectionBody({ id }: { id: SectionId }) {
  const { client, folderId } = useStudio();
  const { t } = useI18n();
  const scope = client ? { client, folderId } : undefined;
  switch (id) {
    case "general": return <GeneralSection />;
    case "appearance": return <AppearanceSection />;
    case "model": return <ModelsPolicySection section="models" />;
    case "keys": return <KeysSection />;
    case "access": return <div className="ss-stack"><ModelsPolicySection section="approvals" /><ModelsPolicySection section="plan" /></div>;
    case "memory": return <DataMemorySection key={folderId} scope={scope} part="memory" />;
    case "subagents": return <SubagentsSection key={client ? "native" : "preview"} scope={scope} />;
    case "skills": return <SkillsSection key={folderId} scope={scope} />;
    case "mcp": return <McpSection key={folderId} scope={scope} />;
    case "hooks": return <div className="ss-stack">
      <HooksSection key={`h-${folderId}`} scope={scope} />
      <h4 className="ss-subtitle">{t("Commands", "Команды")}</h4>
      <CommandsSection key={`c-${folderId}`} scope={scope} />
    </div>;
    case "presets": return <PresetsSection />;
    case "usage": return <UsageBudgetSection />;
    case "diagnostics": return <>
      <DataMemorySection key={folderId} scope={scope} part="diagnostics" />
      <IntelCatalogSection section="intel" />
      <IntelCatalogSection section="catalog" />
    </>;
  }
}

function PageIcon({ icon }: { icon: Page["icon"] }) {
  return icon === "squid" ? <SquidAvatar color={null} size={16} className="sx-nav-squid" /> : <Icon name={icon} />;
}

function SettingsWindow({ page }: { page: Page }) {
  const { closeSettings, openSettings, backends } = useStudio();
  const { t, language } = useI18n();
  const msg = useMessage();
  const horizontal = useSyncExternalStore(watchNavigationWidth, isNarrowNavigation, () => false);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const tabs = useRef(new Map<string, HTMLButtonElement>());
  const uid = useId();
  const [query, setQuery] = useState("");

  const q = query.trim().toLowerCase();
  const matches = useMemo(() => SETTINGS_PAGES.filter((p) => !q || [
    msg(pageKey(p.id)), p.description[0], p.description[1], p.keywords, p.id,
  ].some((s) => s.toLowerCase().includes(q))), [q, msg]);
  // The open page stays reachable even when the search hides it.
  const navPages = matches.some((p) => p.id === page.id) ? matches : [...matches, page];

  useLayoutEffect(() => {
    const dialog = dialogRef.current!;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.open = true;
    dialog.querySelector<HTMLButtonElement>('[role="tab"][aria-selected="true"]')?.focus();
    return () => {
      if (typeof dialog.close === "function") dialog.close();
      else dialog.open = false;
      if (opener?.isConnected) opener.focus({ preventScroll: true });
    };
  }, []);

  useLayoutEffect(() => {
    tabs.current.get(page.id)?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }, [page.id, language, horizontal]);

  function navigate(event: KeyboardEvent<HTMLButtonElement>, id: string) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const list = navPages;
    const index = list.findIndex((item) => item.id === id);
    let next: number;
    switch (event.key) {
      case horizontal ? "ArrowRight" : "ArrowDown": next = (index + 1) % list.length; break;
      case horizontal ? "ArrowLeft" : "ArrowUp": next = (index - 1 + list.length) % list.length; break;
      case "Home": next = 0; break;
      case "End": next = list.length - 1; break;
      default: return;
    }
    event.preventDefault();
    const target = list[next]!;
    openSettings(target.id);
    tabs.current.get(target.id)?.focus();
  }

  function onDialogKey(event: KeyboardEvent<HTMLDialogElement>) {
    if (event.key === "Escape" && !event.nativeEvent.isComposing) {
      // A nested modal (preset dialog) handles its own Escape.
      if ((event.target as HTMLElement).closest?.("dialog") !== dialogRef.current) return;
      event.stopPropagation();
      event.preventDefault();
      closeSettings();
    }
    if (event.key !== "Tab") return;
    const focusable = [
      ...event.currentTarget.querySelectorAll<HTMLElement>(
        'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), summary, [tabindex="0"]',
      ),
    ].filter((el) => el.tabIndex >= 0 && !el.closest("[hidden]") && el.closest("dialog") === dialogRef.current);
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
    if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
  }

  let header: ReactNode = null;
  if (!page.ownHeader) header = <>
    <h1 className="sx-h1">{msg(pageKey(page.id))}</h1>
    <p className="sx-lead">{t(...page.description)}</p>
  </>;

  return (
    <dialog className="studio-settings sx-settings sx-root" data-escape-owner="settings" ref={dialogRef} aria-modal="true"
      aria-labelledby={`${uid}-title`} onKeyDown={onDialogKey}
      onCancel={(event) => { event.preventDefault(); if (event.target === dialogRef.current) closeSettings(); }}>
      <aside className="sx-sett-side">
        <h2 id={`${uid}-title`} className="sx-sr-only">{msg("settings.title")}</h2>
        <div className="sx-sett-top"><span className="sx-logo" aria-hidden="true"><Icon name="layers" size={14} /></span></div>
        <button type="button" className="sx-back" onClick={closeSettings} aria-keyshortcuts="Escape" title={`${msg("settings.back")} (Esc)`}>
          <Icon name="left" />{msg("settings.back")}
        </button>
        <label className="sx-search">
          <Icon name="search" size={14} />
          <input type="search" value={query} placeholder={msg("settings.search")} aria-label={msg("settings.search")}
            onChange={(e) => setQuery(e.currentTarget.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && matches[0]) { e.preventDefault(); openSettings(matches[0].id); }
              if (e.key === "Escape" && query) { e.preventDefault(); e.stopPropagation(); setQuery(""); }
            }} />
        </label>
        <div className="sx-nav" role="tablist" aria-label={msg("settings.sections")} aria-orientation={horizontal ? "horizontal" : "vertical"}>
          {GROUPS.map((group) => {
            const items = navPages.filter((p) => p.group === group);
            if (!items.length) return null;
            return (
              <div className="sx-nav-group" key={group} role="presentation">
                <div className="sx-nav-label" aria-hidden="true">{msg(groupKey(group))}</div>
                {items.map((item) => (
                  <button type="button" key={item.id} className="sx-nav-tab" id={`${uid}-tab-${item.id}`} title={msg(pageKey(item.id))}
                    role="tab" aria-controls={`${uid}-panel`} aria-selected={item.id === page.id} tabIndex={item.id === page.id ? 0 : -1}
                    ref={(el) => { if (el) tabs.current.set(item.id, el); else tabs.current.delete(item.id); }}
                    onClick={() => openSettings(item.id)} onKeyDown={(event) => navigate(event, item.id)}>
                    <PageIcon icon={item.icon} />
                    <span>{msg(pageKey(item.id))}</span>
                  </button>
                ))}
              </div>
            );
          })}
          {!matches.length && <p className="sx-nav-empty" role="status">{msg("settings.noMatches")}</p>}
        </div>
      </aside>
      <div className="sx-canvas">
        <section id={`${uid}-panel`} role="tabpanel" tabIndex={0} aria-labelledby={`${uid}-tab-${page.id}`} className="sx-page" data-page={page.id}>
          <div className="sx-col">
            {backends && BACKEND_PAGES.has(page.id) && <details className="sx-details sx-backends">
              <summary><Icon name="server" size={14} />{msg("settings.backends")}</summary>
              <BackendSwitcher />
            </details>}
            {header}
            <SectionBody id={page.id} />
          </div>
        </section>
      </div>
    </dialog>
  );
}

export default function SettingsView() {
  const { settings } = useStudio();
  if (settings === null) return null;
  const resolved = resolveSettingsSection(settings);
  return <SettingsWindow page={SETTINGS_PAGES.find((page) => page.id === resolved) ?? SETTINGS_PAGES[0]!} />;
}
