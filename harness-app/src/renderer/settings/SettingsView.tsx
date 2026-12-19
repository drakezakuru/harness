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
import Icon, { type IconName } from "../components/icons";
import SquidAvatar from "../components/SquidAvatar";
import "../styles/settings.css";
import "./ui/sx-tokens.css";
import "./ui/controls.css";
import "./settings-mode.css";

export type SectionId =
  | "general" | "model" | "subagents" | "presets" | "tools" | "diagnostics";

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
  { id: "general", group: "basics", icon: "gear", keywords: "folders projects backend resources appearance theme language font keyboard shortcuts папки проекты бэкенд ресурсы тема язык шрифт клавиши сочетания",
    description: ["Folders, interface theme, language and keyboard shortcuts.", "Папки проектов, тема, язык интерфейса и горячие клавиши."] },
  { id: "model", group: "basics", icon: "brain", keywords: "model provider key profile usage tokens cost statistics модель провайдер ключ профиль использование токены стоимость",
    description: ["Model connection, API keys, usage and limits.", "Подключение модели, ключи API, статистика и лимиты."] },
  { id: "subagents", group: "agent", icon: "squid", ownHeader: true, keywords: "roles templates helpers permissions approval plan sandbox роли шаблоны помощники разрешения подтверждение план доступ",
    description: ["Helper templates, permissions and plan approval rules.", "Шаблоны помощников, права доступа и утверждение плана."] },
  { id: "presets", group: "agent", icon: "bookmark", ownHeader: true, keywords: "presets context save apply пресеты контекст сохранить применить",
    description: ["Saved task contexts.", "Сохранённые контексты задач."] },
  { id: "tools", group: "agent", icon: "puzzle", keywords: "mcp servers network skills plugins hooks commands slash серверы сеть скиллы плагины хуки команды",
    description: ["MCP servers, skills, lifecycle hooks and slash commands.", "Серверы MCP, скиллы, хуки жизненного цикла и slash-команды."] },
  { id: "diagnostics", group: "data", icon: "pulse", keywords: "data memory facts nodes diagnostics bundle version intel catalog данные память факты узлы диагностика пакет версия",
    description: ["Project memory, redacted diagnostics bundle and environment facts.", "Память проекта, очищенный пакет диагностики и сведения о среде."] },
];

/** Pages whose content is scoped by the active backend (flags, automations, LLM scope, MCP servers). */
const BACKEND_PAGES: ReadonlySet<SectionId> = new Set<SectionId>(["general", "model", "tools"]);

const LEGACY_MAP: Record<string, SectionId> = {
  workspaces: "general", resources: "general", appearance: "general", keys: "general",
  models: "model", usage: "model",
  plan: "subagents", approvals: "subagents", access: "subagents",
  skills: "tools", mcp: "tools", hooks: "tools", commands: "tools",
  memory: "diagnostics", data: "diagnostics", "data-memory": "diagnostics", nodes: "diagnostics", intel: "diagnostics", catalog: "diagnostics",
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
    case "general": return <div className="ss-stack">
      <GeneralSection />
      <AppearanceSection />
      <details className="sx-details">
        <summary><Icon name="term" size={14} />{t("Keyboard shortcuts", "Горячие клавиши")}</summary>
        <KeysSection />
      </details>
    </div>;
    case "model": return <div className="ss-stack">
      <ModelsPolicySection section="models" />
      <details className="sx-details">
        <summary><Icon name="clock" size={14} />{t("Usage & limits", "Статистика и лимиты")}</summary>
        <UsageBudgetSection />
      </details>
    </div>;
    case "subagents": return <div className="ss-stack">
      <SubagentsSection key={client ? "native" : "preview"} scope={scope} />
      <details className="sx-details">
        <summary><Icon name="shield" size={14} />{t("Access, sandbox & plan approval", "Доступ, песочница и утверждение плана")}</summary>
        <div className="ss-stack">
          <ModelsPolicySection section="approvals" />
          <ModelsPolicySection section="plan" />
        </div>
      </details>
    </div>;
    case "presets": return <PresetsSection />;
    case "tools": return <div className="ss-stack">
      <details className="sx-details" open>
        <summary><Icon name="net" size={14} />{t("MCP servers", "MCP-серверы")}</summary>
        <McpSection key={`m-${folderId}`} scope={scope} />
      </details>
      <details className="sx-details">
        <summary><Icon name="puzzle" size={14} />{t("Skills & plugins", "Скиллы и плагины")}</summary>
        <SkillsSection key={`s-${folderId}`} scope={scope} />
      </details>
      <details className="sx-details">
        <summary><Icon name="cmd" size={14} />{t("Hooks & slash commands", "Хуки и slash-команды")}</summary>
        <div className="ss-stack">
          <HooksSection key={`h-${folderId}`} scope={scope} />
          <h4 className="ss-subtitle">{t("Commands", "Команды")}</h4>
          <CommandsSection key={`c-${folderId}`} scope={scope} />
        </div>
      </details>
    </div>;
    case "diagnostics": return <div className="ss-stack">
      <DataMemorySection key={`d-${folderId}`} scope={scope} part="diagnostics" />
      <details className="sx-details">
        <summary><Icon name="bookmark" size={14} />{t("Project memory", "Память проекта")}</summary>
        <DataMemorySection key={`mem-${folderId}`} scope={scope} part="memory" />
      </details>
      <details className="sx-details">
        <summary><Icon name="book" size={14} />{t("Sources & catalog", "Источники и каталог")}</summary>
        <div className="ss-stack">
          <IntelCatalogSection section="intel" />
          <IntelCatalogSection section="catalog" />
        </div>
      </details>
    </div>;
  }
}

function PageIcon({ icon }: { icon: Page["icon"] }) {
  return icon === "squid" ? <SquidAvatar mono size={16} className="sx-nav-squid" /> : <Icon name={icon} />;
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
