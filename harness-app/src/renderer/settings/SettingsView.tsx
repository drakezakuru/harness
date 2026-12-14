import { useId, useLayoutEffect, useRef, useSyncExternalStore, type KeyboardEvent } from "react";
import {
  Activity, BookOpen, Bot, ChartColumn, Cpu, Database, Eye, Settings2, Terminal, Webhook, Plug, X, type LucideIcon,
} from "lucide-react";
import { useI18n } from "../i18n";
import { useStudio } from "../studio";
import AppearanceSection from "./AppearanceSection";
import BackendSwitcher from "./BackendSwitcher";
import CommandsSection from "./CommandsSection";
import DataMemorySection from "./DataMemorySection";
import GeneralSection from "./GeneralSection";
import HooksSection from "./HooksSection";
import McpSection from "./McpSection";
import ModelsPolicySection from "./ModelsPolicySection";
import SkillsSection from "./SkillsSection";
import SubagentsSection from "./SubagentsSection";
import UsageBudgetSection from "./UsageBudgetSection";
import "../styles/settings.css";

export type SectionId =
  | "general"
  | "appearance"
  | "model"
  | "subagents"
  | "skills"
  | "commands"
  | "hooks"
  | "mcp"
  | "usage"
  | "data";

type TextPair = readonly [en: string, ru: string];
const groupNames = {
  basics: ["Basics", "Основные"],
  agents: ["Agents & Tools", "Агенты и инструменты"],
  data: ["Data & Usage", "Данные и учёт"],
} as const;

type Page = {
  id: SectionId;
  label: TextPair;
  icon: LucideIcon;
  group: keyof typeof groupNames;
  description: TextPair;
};

export const SETTINGS_PAGES: Page[] = [
  {
    id: "general",
    label: ["General", "Общие"],
    icon: Cpu,
    group: "basics",
    description: [
      "Manage project folders, choose an execution mode, and review desktop resources.",
      "Управляйте папками, выбирайте режим запуска и просматривайте ресурсы приложения.",
    ],
  },
  {
    id: "appearance",
    label: ["Appearance", "Оформление"],
    icon: Eye,
    group: "basics",
    description: [
      "Choose the interface language, theme, and font sizes for this studio.",
      "Выберите язык интерфейса, тему и размеры шрифтов студии.",
    ],
  },
  {
    id: "model",
    label: ["Model", "Модель"],
    icon: Settings2,
    group: "basics",
    description: [
      "Choose a model and configure typed permission modes.",
      "Выберите модель и настройте режим разрешений.",
    ],
  },
  {
    id: "subagents",
    label: ["Subagents", "Субагенты"],
    icon: Bot,
    group: "agents",
    description: [
      "Configure local roles, read-only guards, model overrides, and AGENTS.md injection.",
      "Настройте локальные роли, ограничения read-only, модели и подключение AGENTS.md.",
    ],
  },
  {
    id: "skills",
    label: ["Skills", "Скиллы"],
    icon: BookOpen,
    group: "agents",
    description: [
      "Progressive SKILL.md index and local sha256 trust management.",
      "Индекс SKILL.md и управление локальным доверием по sha256.",
    ],
  },
  {
    id: "commands",
    label: ["Commands", "Команды"],
    icon: Terminal,
    group: "agents",
    description: [
      "Project slash-commands from .harness/commands/*.md with single-pass preview.",
      "Проектные slash-команды из .harness/commands/*.md с предпросмотром.",
    ],
  },
  {
    id: "hooks",
    label: ["Hooks", "Хуки"],
    icon: Webhook,
    group: "agents",
    description: [
      "Lifecycle hooks with sha256 trust and fail-closed blocking.",
      "Хуки жизненного цикла с доверием sha256 и fail-closed блокировкой.",
    ],
  },
  {
    id: "mcp",
    label: ["MCP", "MCP"],
    icon: Plug,
    group: "agents",
    description: [
      "Model Context Protocol servers with default-deny and network-gate checks.",
      "Серверы MCP с default-deny и проверкой через network gate.",
    ],
  },
  {
    id: "usage",
    label: ["Usage", "Использование"],
    icon: ChartColumn,
    group: "data",
    description: [
      "Conversation activity, tokens, cost tracking status, and limits.",
      "Активность диалогов, токены, статус учёта стоимости и лимиты.",
    ],
  },
  {
    id: "data",
    label: ["Data", "Данные"],
    icon: Database,
    group: "data",
    description: [
      "Project Memory facts, redacted diagnostics bundles, and diagnostics.",
      "Факты памяти проекта, очищенные пакеты диагностики и отчёты.",
    ],
  },
];

const LEGACY_MAP: Record<string, SectionId> = {
  workspaces: "general",
  resources: "general",
  nodes: "data",
  models: "model",
  plan: "model",
  approvals: "model",
  intel: "data",
  catalog: "data",
};

export function resolveSettingsSection(raw: string | null): SectionId {
  if (!raw) return "general";
  const cleaned = raw.startsWith("settings.") ? raw.slice("settings.".length) : raw;
  const direct = SETTINGS_PAGES.find((p) => p.id === cleaned);
  if (direct) return direct.id;
  return LEGACY_MAP[cleaned] ?? "general";
}

const groups = [...new Set(SETTINGS_PAGES.map((page) => page.group))];
const narrowNavigation = "(max-width: 540px)";
function watchNavigationWidth(onChange: () => void) {
  const query = window.matchMedia?.(narrowNavigation);
  query?.addEventListener("change", onChange);
  return () => query?.removeEventListener("change", onChange);
}
const isNarrowNavigation = () => window.matchMedia?.(narrowNavigation).matches ?? false;

function SectionBody({ id }: { id: SectionId }) {
  const { client, folderId } = useStudio();
  const scope = client ? { client, folderId } : undefined;
  switch (id) {
    case "general":
      return <GeneralSection />;
    case "appearance":
      return <AppearanceSection />;
    case "model":
      return <ModelsPolicySection section="models" />;
    case "subagents":
      return <SubagentsSection key={folderId} scope={scope} />;
    case "skills":
      return <SkillsSection key={folderId} scope={scope} />;
    case "commands":
      return <CommandsSection key={folderId} scope={scope} />;
    case "hooks":
      return <HooksSection key={folderId} scope={scope} />;
    case "mcp":
      return <McpSection key={folderId} scope={scope} />;
    case "usage":
      return <UsageBudgetSection />;
    case "data":
      return <DataMemorySection key={folderId} scope={scope} />;
  }
}

function SettingsDialog({ page }: { page: Page }) {
  const { closeSettings, openSettings } = useStudio();
  const { t } = useI18n();
  const horizontal = useSyncExternalStore(watchNavigationWidth, isNarrowNavigation, () => false);
  const text = ([en, ru]: TextPair) => t(en, ru);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const tabs = useRef(new Map<string, HTMLButtonElement>());
  const uid = useId();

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
    const selected = tabs.current.get(page.id);
    const reveal = () => selected?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
    reveal();
    const rail = selected?.closest('[role="tablist"]');
    if (rail && typeof ResizeObserver !== "undefined") {
      const observer = new ResizeObserver(reveal);
      observer.observe(rail);
      return () => observer.disconnect();
    }
  }, [page.id, t, horizontal]);

  function navigate(event: KeyboardEvent<HTMLButtonElement>, id: string) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const index = SETTINGS_PAGES.findIndex((item) => item.id === id);
    let next: number;
    switch (event.key) {
      case horizontal ? "ArrowRight" : "ArrowDown":
        next = (index + 1) % SETTINGS_PAGES.length;
        break;
      case horizontal ? "ArrowLeft" : "ArrowUp":
        next = (index - 1 + SETTINGS_PAGES.length) % SETTINGS_PAGES.length;
        break;
      case "Home":
        next = 0;
        break;
      case "End":
        next = SETTINGS_PAGES.length - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    const target = SETTINGS_PAGES[next]!;
    openSettings(target.id);
    tabs.current.get(target.id)?.focus();
  }

  function onDialogKey(event: KeyboardEvent<HTMLDialogElement>) {
    if (event.key === "Escape" && !event.nativeEvent.isComposing) {
      event.stopPropagation();
      event.preventDefault();
      closeSettings();
    }
    if (event.key !== "Tab") return;
    const focusable = [
      ...event.currentTarget.querySelectorAll<HTMLElement>(
        'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex="0"]',
      ),
    ].filter((el) => el.tabIndex >= 0 && !el.closest("[hidden]"));
    const first = focusable[0],
      last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last?.focus();
    }
    if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first?.focus();
    }
  }

  return (
    <dialog
      className="studio-settings"
      data-escape-owner="settings"
      ref={dialogRef}
      aria-modal="true"
      aria-labelledby={`${uid}-title`}
      onKeyDown={onDialogKey}
      onCancel={(event) => {
        event.preventDefault();
        closeSettings();
      }}
    >
      <header className="ss-header">
        <span className="ss-mark" aria-hidden="true">
          <Settings2 size={18} />
        </span>
        <h2 id={`${uid}-title`}>{t("Settings", "Настройки")}</h2>
        <button
          className="ss-close"
          type="button"
          aria-label={t("Close settings", "Закрыть настройки")}
          onClick={closeSettings}
        >
          <kbd aria-hidden="true">Esc</kbd>
          <X size={17} aria-hidden="true" />
        </button>
      </header>
      <BackendSwitcher />
      <div className="ss-columns" data-horizontal={horizontal || undefined}>
        <div
          className="ss-rail"
          role="tablist"
          aria-label={t("Settings sections", "Разделы настроек")}
          aria-orientation={horizontal ? "horizontal" : "vertical"}
        >
          {groups.map((group) => (
            <div className="ss-nav-group" key={group} role="presentation">
              <div className="ss-kicker ss-group-label" aria-hidden="true">
                {text(groupNames[group])}
              </div>
              {SETTINGS_PAGES.filter((item) => item.group === group).map((item) => (
                <button
                  type="button"
                  key={item.id}
                  className="ss-nav-tab"
                  id={`${uid}-tab-${item.id}`}
                  title={text(item.label)}
                  role="tab"
                  aria-controls={`${uid}-panel-${item.id}`}
                  aria-selected={item.id === page.id}
                  tabIndex={item.id === page.id ? 0 : -1}
                  ref={(el) => {
                    if (el) tabs.current.set(item.id, el);
                    else tabs.current.delete(item.id);
                  }}
                  onClick={() => openSettings(item.id)}
                  onKeyDown={(event) => navigate(event, item.id)}
                >
                  <item.icon size={16} aria-hidden="true" />
                  <span>{text(item.label)}</span>
                </button>
              ))}
            </div>
          ))}
        </div>
        {SETTINGS_PAGES.map((item) => (
          <section
            key={item.id}
            id={`${uid}-panel-${item.id}`}
            role="tabpanel"
            tabIndex={0}
            aria-labelledby={`${uid}-tab-${item.id}`}
            className="ss-page"
            hidden={page.id !== item.id}
          >
            {item.id === page.id && (
              <div className="ss-page-inner">
                <div className="ss-crumb">
                  <Activity size={12} aria-hidden="true" />
                  <span>{text(groupNames[item.group])}</span>
                </div>
                <h3 className="ss-page-title">{text(item.label)}</h3>
                <p className="ss-lead">{text(item.description)}</p>
                <SectionBody id={item.id} />
              </div>
            )}
          </section>
        ))}
      </div>
    </dialog>
  );
}

export default function SettingsView() {
  const { settings } = useStudio();
  if (settings === null) return null;
  const resolved = resolveSettingsSection(settings);
  return <SettingsDialog page={SETTINGS_PAGES.find((page) => page.id === resolved) ?? SETTINGS_PAGES[0]!} />;
}
