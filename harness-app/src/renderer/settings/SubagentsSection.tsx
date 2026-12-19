// Settings → Субагенты (mock-up `subagents`, W046-14): user and built-in templates through IPC `subagents.*`.
// The editor (mock-up `editor`) is a lazy chunk. Project roles from 0.1.4.5 stay below the list.
import { lazy, Suspense, useCallback, useEffect, useMemo, useState } from "react";
import { useI18n, useMessage } from "../i18n";
import type { NativeSettingsScope } from "./nativeSettings";
import { demoSubagents, nativeSubagents, toolsBadge, type SubagentSource, type SubagentTemplate } from "./subagentModel";
import Icon from "../components/icons";
import SquidAvatar from "../components/SquidAvatar";
import { Toggle } from "./ui/controls";
import { fill } from "./ui/i18n";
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
  const { language } = useI18n();
  const msg = useMessage();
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
        setNotice(fill(msg("settings.subagents.deleted"), { name: row.title }));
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
      <Suspense fallback={<p className="sx-muted" role="status">{msg("settings.subagents.loadingEditor")}</p>}>
        <SubagentEditor source={source} template={template} taken={new Set(load.items.map((r) => r.slug))}
          onClose={(changed) => { setEditing(null); if (changed) void reload(); }} />
      </Suspense>
    );
  }

  const row = (item: SubagentTemplate) => {
    const enabled = item.enabled !== false;
    const modelBadge = item.model === "inherit" ? msg("settings.subagents.modelInherit") : item.model;
    // Built-in roles are read-only in the core; their toggle stays informational.
    const canToggle = source.supportsEnabled && !item.builtin;
    return (
      <div className="sx-row sx-subagent" role="listitem" key={item.slug} data-slug={item.slug}>
        <SquidAvatar color={item.color} />
        <div className="sx-row-text">
          <div className="sx-row-title">
            <button type="button" className="sx-link" onClick={() => setEditing(item.slug)}
              title={item.builtin ? msg("settings.subagents.view") : msg("settings.subagents.edit")}>
              {item.title}
            </button>
            <span className="sx-chiptag">{modelBadge}</span>
            <span className="sx-chiptag">{toolsBadge(item, language)}</span>
          </div>
          {item.description && <div className="sx-row-desc">{item.description}</div>}
        </div>
        <div className="sx-row-control">
          <Toggle checked={enabled} label={fill(msg("settings.subagents.enabled"), { name: item.title })}
            disabled={!canToggle || pending === item.slug} onChange={(next) => void toggle(item, next)} />
          {!item.builtin && (
            <button type="button" className="sx-icon-btn" title={msg("settings.common.delete")}
              aria-label={fill(msg("settings.common.deleteNamed"), { name: item.title })} disabled={pending === item.slug} onClick={() => void remove(item)}>
              <Icon name="trash" />
            </button>
          )}
        </div>
      </div>
    );
  };

  return (
    <div className="sx-subagents">
      <h1 className="sx-h1">{msg("settings.page.subagents")}</h1>
      <p className="sx-lead">{msg("settings.subagents.lead")}</p>
      <div className="sx-tools">
        <span className="sx-scope"><Icon name="folder" size={14} />{msg("settings.common.thisComputer")}</span>
        <span className="sx-tools-r">
          <label className="sx-search sx-search-inline">
            <Icon name="search" size={14} />
            <input type="search" value={query} onChange={(e) => setQuery(e.currentTarget.value)} placeholder={msg("settings.common.searchPlaceholder")}
              aria-label={msg("settings.subagents.search")} />
          </label>
          <button type="button" className="sx-icon-btn" title={msg("settings.common.refresh")} aria-label={msg("settings.common.refresh")} onClick={() => void reload()}>
            <Icon name="refresh" />
          </button>
          <button type="button" className="sx-btn sx-btn-p" onClick={() => setEditing("")}><Icon name="plus" size={14} />{msg("settings.common.new")}</button>
        </span>
      </div>
      {load.status === "loading" && !load.items.length && <p className="sx-muted" role="status">{msg("settings.subagents.loading")}</p>}
      {load.error && <p className="sx-error" role="alert">{load.error}</p>}
      {notice && <p className="sx-muted" role="status">{notice}</p>}
      {load.status !== "error" && load.items.length > 0 && (
        <>
          <div className="sx-caption">{msg("settings.subagents.custom")} · {own.length}</div>
          {own.length ? <div className="sx-group" role="list" aria-label={msg("settings.subagents.customList")}>{own.map(row)}</div>
            : <div className="sx-group sx-empty-row">{q ? msg("settings.subagents.nothingFound") : msg("settings.subagents.customEmpty")}</div>}
          {builtin.length > 0 && <>
            <div className="sx-caption sx-caption-gap">{msg("settings.subagents.builtin")}</div>
            <div className="sx-group" role="list" aria-label={msg("settings.subagents.builtinList")}>{builtin.map(row)}</div>
          </>}
        </>
      )}
      {scope && <details className="sx-details">
        <summary>{msg("settings.roles.summary")}</summary>
        <WorkspaceRoles scope={scope} />
      </details>}
    </div>
  );
}
