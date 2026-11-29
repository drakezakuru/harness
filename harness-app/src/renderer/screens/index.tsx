// Central IDE screens. Every screen binds to a typed client from ./api — there are no fetch() calls, no invented
// routes and no hard-coded server URLs in the renderer. Mutations always go through the catalog-confirmation path.
import { useState } from "react";
import { Panel, Rows, toRows, useResource } from "./shared";
import { useWorkspace } from "../workspace";
import { PRESETS, type Preset } from "../api/royControl";

function useNotice() {
  const [notice, setNotice] = useState<string | null>(null);
  const run = (work: () => Promise<unknown>) => void work()
    .then((value) => setNotice(`OK: ${JSON.stringify(value).slice(0, 160)}`))
    .catch((err) => setNotice(`Ошибка: ${err instanceof Error ? err.message : String(err)}`));
  return { notice, run };
}

export function ChatScreen() {
  const { apis, events, send, loading, taskId } = useWorkspace();
  const [text, setText] = useState("");
  const conductor = useResource(() => apis.royalApi.conductor(), [apis]);
  const lines = events.filter((event) => event.kind === "protocol" && event.op === "task.run");
  return (
    <div className="screen chat-screen">
      <Panel title="Главный чат" actions={<span className="muted">{taskId ? `задача ${taskId}` : "без задачи"}</span>}>
        <div className="session-line">
          сессия: <code>{String((conductor.data as Record<string, unknown> | null)?.session_id ?? "—")}</code>
        </div>
        <div className="chat-log" aria-label="chat log">
          {lines.length === 0 && <p className="muted">Сообщения уходят на привязанную папку через flow «run» (preview → запуск).</p>}
          {lines.map((event, i) => <p key={i}>{event.kind === "protocol" ? event.message : ""}</p>)}
        </div>
        <form className="chat-form" onSubmit={(e) => {
          e.preventDefault();
          if (!text.trim()) return;
          const value = text;
          setText("");
          void send(value);
        }}>
          <textarea aria-label="сообщение главному агенту" value={text} onChange={(e) => setText(e.target.value)} rows={3} />
          <button type="submit" disabled={loading || !text.trim()}>Отправить на workspace</button>
        </form>
      </Panel>
    </div>
  );
}

export function PlanScreen() {
  const { apis } = useWorkspace();
  const conductor = useResource(() => apis.royalApi.conductor(), [apis]);
  const { notice, run } = useNotice();
  return (
    <Panel title="План" actions={<button type="button" onClick={conductor.reload}>Обновить</button>}>
      {conductor.error && <p className="error">{conductor.error}</p>}
      <Rows rows={toRows(conductor.data)} />
      <div className="row-actions">
        {toRows(conductor.data).map((row, i) => {
          const planId = String(row.plan_id ?? row.id ?? "");
          if (!planId) return null;
          return (
            <span key={`${planId}-${i}`}>
              <button type="button" onClick={() => run(() => apis.royalApi.dryRun(planId))}>dry-run {planId.slice(0, 8)}</button>
              <button type="button" onClick={() => run(() => apis.royalApi.launch(planId))}>launch</button>
            </span>
          );
        })}
      </div>
      {notice && <p className="muted">{notice}</p>}
    </Panel>
  );
}

export function TasksScreen() {
  const { apis, setTaskId, taskId } = useWorkspace();
  const [query, setQuery] = useState("");
  const tasks = useResource(() => apis.royalApi.tasks(), [apis]);
  const tree = useResource(() => (taskId ? apis.royalApi.tree(taskId) : Promise.resolve(null)), [apis, taskId]);
  const allRows = toRows(tasks.data);
  const filtered = query.trim()
    ? allRows.filter((row) => JSON.stringify(row).toLowerCase().includes(query.trim().toLowerCase()))
    : allRows;
  return (
    <div className="screen">
      <Panel title="Задачи и дерево" actions={
        <div className="row-actions">
          <input aria-label="поиск по истории" placeholder="поиск по задачам…" value={query} onChange={(e) => setQuery(e.target.value)} />
          <button type="button" onClick={tasks.reload}>Обновить</button>
        </div>
      }>
        <Rows rows={filtered.map((row) => ({
          ...row,
          cost: row.cost_usd == null ? "неизвестно" : Number(row.cost_usd).toFixed(4),
          open: <button type="button" onClick={() => setTaskId(String(row.task_id ?? row.id))}>открыть</button>,
        }))} />
      </Panel>
      {taskId && <Panel title={`Дерево ${taskId.slice(0, 8)}`}><Rows rows={toRows(tree.data)} /></Panel>}
    </div>
  );
}

type IntelTab = "findings" | "owner" | "feed" | "feeds";
export function FindingsScreen() {
  const { apis } = useWorkspace();
  const [tab, setTab] = useState<IntelTab>("findings");
  const data = useResource(() => {
    if (tab === "owner") return apis.findings.ownerActions();
    if (tab === "feed") return apis.findings.feed();
    if (tab === "feeds") return apis.findings.feeds();
    return apis.findings.list();
  }, [apis, tab]);
  return (
    <Panel title="Разведка и находки" actions={<nav className="tabs" aria-label="разведка">
      {(["findings", "owner", "feed", "feeds"] as IntelTab[]).map((name) => (
        <button type="button" key={name} aria-current={tab === name ? "true" : undefined} onClick={() => setTab(name)}>{name}</button>
      ))}
    </nav>}>
      {data.error && <p className="error">{data.error}</p>}
      <Rows rows={toRows(data.data)} empty="Нет находок" />
    </Panel>
  );
}

type FinanceTab = "budget" | "usage" | "tokens" | "limits";
export function FinanceScreen() {
  const { apis } = useWorkspace();
  const [tab, setTab] = useState<FinanceTab>("budget");
  const data = useResource(() => {
    if (tab === "usage") return apis.budget.usage();
    if (tab === "tokens") return apis.budget.tokens();
    if (tab === "limits") return apis.budget.limits();
    return apis.budget.view();
  }, [apis, tab]);
  return (
    <Panel title="Бюджет, расход и модели" actions={<nav className="tabs" aria-label="финансы">
      {(["budget", "usage", "tokens", "limits"] as FinanceTab[]).map((name) => (
        <button type="button" key={name} aria-current={tab === name ? "true" : undefined} onClick={() => setTab(name)}>{name}</button>
      ))}
    </nav>}>
      {data.error && <p className="error">{data.error}</p>}
      <Rows rows={toRows(data.data)} />
    </Panel>
  );
}

export function ServersScreen() {
  const { apis, doctor, doctorCheck, loading } = useWorkspace();
  const nodes = useResource(() => apis.api.nodes(), [apis]);
  const copies = useResource(() => apis.api.copies(), [apis]);
  const rollbacks = useResource(() => apis.api.rollbackPoints(), [apis]);
  const { notice, run } = useNotice();
  const nodeRows = toRows(nodes.data);
  const serverId = String((nodeRows[0] ?? {}).server_id ?? "");
  return (
    <div className="screen">
      <Panel title="Серверы и сервисы" actions={<button type="button" disabled={loading} onClick={() => void doctorCheck()}>Doctor</button>}>
        <Rows rows={nodeRows.map((row) => ({
          ...row,
          readiness: row.stale ? "неизвестная готовность" : (row.dispatch_ready === false ? `заблокирован (${row.pause_reason ?? "dispatch_off"})` : "готов"),
        }))} />
        <div className="row-actions">
          {(["start", "stop", "restart"] as const).map((action) => (
            <button type="button" key={action} disabled={!serverId}
              onClick={() => run(() => apis.royControl.worker(serverId, action))}>worker {action}</button>
          ))}
          {PRESETS.map((preset: Preset) => (
            <button type="button" key={preset} disabled={!serverId}
              onClick={() => run(() => apis.royControl.check(serverId, preset))}>{preset}</button>
          ))}
        </div>
        {notice && <p className="muted">{notice}</p>}
        {doctor && <p className={doctor.ok ? "muted" : "error"}>doctor: {doctor.ok ? "ok" : doctor.error?.message} · {doctor.frames.length} кадров</p>}
      </Panel>
      <Panel title="Копии и откат"><Rows rows={[...toRows(copies.data), ...toRows(rollbacks.data)]} /></Panel>
    </div>
  );
}

export function CatalogScreen({ area, title }: { area: string; title: string }) {
  const { apis } = useWorkspace();
  const catalog = useResource(() => apis.client.catalog(), [apis]);
  const data = useResource(() => {
    if (!catalog.data) return Promise.resolve([]);
    const action = catalog.data.list(area).find((a) => a.kind === "read");
    return action ? apis.client.parityData<unknown>(action.id) : Promise.resolve([]);
  }, [apis, area, catalog.data]);
  return (
    <Panel title={title} actions={<button type="button" onClick={catalog.reload}>Каталог</button>}>
      {data.error && <p className="error">{data.error}</p>}
      <Rows rows={toRows(data.data)} empty="Раздел пока не вернул строк" />
    </Panel>
  );
}
