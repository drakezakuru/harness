// Settings → Субагенты (mock-up `subagents`, W046-14): user and built-in templates through IPC `subagents.*`.
// The editor (mock-up `editor`) is a lazy chunk. Project roles from 0.1.4.5 stay below the list.
import { lazy, Suspense, useCallback, useEffect, useMemo, useState } from "react";
import { useI18n } from "../i18n";
import type { NativeSettingsScope } from "./nativeSettings";
import { demoSubagents, nativeSubagents, toolsBadge, type SubagentSource, type SubagentTemplate } from "./subagentModel";
import { Icon } from "./ui/icons";
import { SquidAvatar } from "./ui/SquidAvatar";
import { Toggle } from "./ui/controls";
import WorkspaceRoles from "./WorkspaceRoles";

export type { LocalRoleEntry } from "./WorkspaceRoles";

const SubagentEditor = lazy(() => import("./SubagentEditor"));

let previewSource: SubagentSource | null = null;
/** One in-memory demo list per window, so edits survive switching settings pages in the web preview. */
function previewSubagents(): SubagentSource {
  previewSource ??= demoSubagents();
  return previewSource;
}
/** Test hook. */
export function resetPreviewSubagents() { previewSource = null; }

type Load = { status: "loading" | "ready" | "error"; items: SubagentTemplate[]; error: string | null };

export default function SubagentsSection({ scope }: { scope?: NativeSettingsScope }) {
  const { t } = useI18n();
  const client = scope?.client;
  const source = useMemo(() => (client ? nativeSubagents(client) : previewSubagents()), [client]);
  const [load, setLoad] = useState<Load>({ status: "loading", items: [], error: null });
  const [query, setQuery] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [pending, setPending] = useState<string | null>(null);

  const reload = useCallback(async () => {
    setLoad((prev) => ({ ...prev, status: "loading", error: null }));
    try {
      setLoad({ status: "ready", items: await source.list(), error: null });
    } catch (e) {
      setLoad({ status: "error", items: [], error: e instanceof Error ? e.message : String(e) });
    }
  }, [source]);
  useEffect(() => { void reload(); }, [reload]);

  const q = query.trim().toLowerCase();
  const visible = load.items.filter((row) => !q || [row.title, row.slug, row.description].some((s) => s.toLowerCase().includes(q)));
  const own = visible.filter((row) => !row.builtin);
  const builtin = visible.filter((row) => row.builtin);

  async function toggle(row: SubagentTemplate, enabled: boolean) {
    setPending(row.slug); setNotice(null);
    try {
      const saved = await source.save({
        slug: row.slug, title: row.title, description: row.description, color: row.color ?? "blue", model: row.model,
        tools: [...row.tools], readOnly: row.readOnly, injectAgentsMd: row.injectAgentsMd, prompt: row.prompt || row.title, enabled,
      });
      if (saved) setLoad((prev) => ({ ...prev, items: prev.items.map((r) => (r.slug === row.slug ? { ...r, enabled } : r)) }));
    } catch (e) {
      setNotice(e instanceof Error ? e.message : String(e));
    } finally {
      setPending(null);
    }
  }

  async function remove(row: SubagentTemplate) {
    setPending(row.slug); setNotice(null);
    try {
      if (await source.remove(row.slug)) {
        setNotice(t(`Deleted ${row.title}.`, `Шаблон «${row.title}» удалён.`));
        await reload();
      }
    } catch (e) {
      setNotice(e instanceof Error ? e.message : String(e));
    } finally {
      setPending(null);
    }
  }

  if (editing !== null) {
    const template = editing === "" ? null : load.items.find((row) => row.slug === editing) ?? null;
    return (
      <Suspense fallback={<p className="sx-muted" role="status">{t("Loading the editor…", "Загрузка редактора…")}</p>}>
        <SubagentEditor source={source} template={template} taken={new Set(load.items.map((r) => r.slug))}
          onClose={(changed) => { setEditing(null); if (changed) void reload(); }} />
      </Suspense>
    );
  }

  const row = (item: SubagentTemplate) => {
    const enabled = item.enabled !== false;
    const modelBadge = item.model === "inherit" ? t("as the task", "как у задачи") : item.model;
    // Built-in roles are read-only in the core; their toggle stays informational.
    const canToggle = source.supportsEnabled && !item.builtin;
    return (
      <div className="sx-row sx-subagent" role="listitem" key={item.slug} data-slug={item.slug}>
        <SquidAvatar color={item.color} />
        <div className="sx-row-text">
          <div className="sx-row-title">
            <button type="button" className="sx-link" onClick={() => setEditing(item.slug)}
              title={item.builtin ? t("View template", "Открыть шаблон") : t("Edit template", "Изменить шаблон")}>
              {item.title}
            </button>
            <span className="sx-chiptag">{modelBadge}</span>
            <span className="sx-chiptag">{toolsBadge(item, t)}</span>
          </div>
          {item.description && <div className="sx-row-desc">{item.description}</div>}
        </div>
        <div className="sx-row-control">
          <Toggle checked={enabled} label={t(`Enabled: ${item.title}`, `Включён: ${item.title}`)} disabled={!canToggle || pending === item.slug}
            onChange={(next) => void toggle(item, next)} />
          {!item.builtin && (
            <button type="button" className="sx-icon-btn" title={t("Delete", "Удалить")} aria-label={t(`Delete ${item.title}`, `Удалить ${item.title}`)}
              disabled={pending === item.slug} onClick={() => void remove(item)}>
              <Icon name="trash" />
            </button>
          )}
        </div>
      </div>
    );
  };

  return (
    <div className="sx-subagents">
      <h1 className="sx-h1">{t("Subagents", "Субагенты")}</h1>
      <p className="sx-lead">{t("Helper templates the agent starts for parts of a task. A role is a name, tools and instructions.",
        "Шаблоны помощников, которых агент запускает для частей задачи. Роль = имя, инструменты и инструкции.")}</p>
      <div className="sx-tools">
        <span className="sx-scope"><Icon name="folder" size={14} />{t("This computer · User", "Этот компьютер · Пользователь")}</span>
        <span className="sx-tools-r">
          <label className="sx-search sx-search-inline">
            <Icon name="search" size={14} />
            <input type="search" value={query} onChange={(e) => setQuery(e.currentTarget.value)} placeholder={t("Search", "Поиск")}
              aria-label={t("Search subagents", "Поиск субагентов")} />
          </label>
          <button type="button" className="sx-icon-btn" title={t("Refresh", "Обновить")} aria-label={t("Refresh", "Обновить")} onClick={() => void reload()}>
            <Icon name="refresh" />
          </button>
          <button type="button" className="sx-btn sx-btn-p" onClick={() => setEditing("")}><Icon name="plus" size={14} />{t("New", "Новый")}</button>
        </span>
      </div>
      {load.status === "loading" && !load.items.length && <p className="sx-muted" role="status">{t("Loading templates…", "Загрузка шаблонов…")}</p>}
      {load.error && <p className="sx-error" role="alert">{load.error}</p>}
      {notice && <p className="sx-muted" role="status">{notice}</p>}
      {load.status !== "error" && load.items.length > 0 && (
        <>
          <div className="sx-caption">{t(`Custom · ${own.length}`, `Свои · ${own.length}`)}</div>
          {own.length ? <div className="sx-group" role="list" aria-label={t("Custom subagents", "Свои субагенты")}>{own.map(row)}</div>
            : <div className="sx-group sx-empty-row">{q ? t("Nothing found.", "Ничего не найдено.") : t("No custom templates yet. Create one with «New».", "Своих шаблонов пока нет. Создайте первый кнопкой «Новый».")}</div>}
          {builtin.length > 0 && <>
            <div className="sx-caption sx-caption-gap">{t("Built-in", "Встроенные")}</div>
            <div className="sx-group" role="list" aria-label={t("Built-in subagents", "Встроенные субагенты")}>{builtin.map(row)}</div>
          </>}
        </>
      )}
      {scope && <details className="sx-details">
        <summary>{t("Project roles", "Роли проекта")}</summary>
        <WorkspaceRoles scope={scope} />
      </details>}
    </div>
  );
}
