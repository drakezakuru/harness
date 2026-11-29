// Right inspector: the selected subagent's live action stream, steer directives and branch controls.
// Frames arrive over the typed bridge event channel; steering goes through the catalog-checked royalApi client.
import { useState } from "react";
import { useWorkspace } from "../workspace";

const FILTERS = ["Все", "Инструмент", "Браузер", "Мысль", "JEV", "Ключ"] as const;
type Filter = (typeof FILTERS)[number];

export default function RightInspector() {
  const { agent, setAgent, taskId, setTaskId, events, steer, steerStatus, cancelTask, cancelStatus, loading, swarmStatus } = useWorkspace();
  const [filter, setFilter] = useState<Filter>("Все");
  const [text, setText] = useState("");
  const [draftId, setDraftId] = useState(taskId ?? "");
  const frames = events
    .filter((event) => event.kind === "frame")
    .map((event) => (event.kind === "frame" ? event.frame : null))
    .filter((f): f is Record<string, unknown> => Boolean(f))
    .filter((f) => !taskId || !f.task_id || String(f.task_id) === taskId);
  const dynamicAgents = Array.from(new Set(["root", ...frames.map((f) => String(f.agent ?? "")).filter(Boolean)]));
  const visible = frames.filter((frame) => {
    if (filter === "Все") return true;
    const type = String(frame.type ?? frame.kind ?? "");
    return type.toLowerCase().includes(filter.toLowerCase());
  });
  return (
    <aside className="inspector" aria-label="Subagent and server inspector">
      <h2>Инспектор субагента</h2>
      <p className="session-line">Рой: {swarmStatus}</p>
      {!taskId && <p className="muted">Задача не выбрана</p>}
      <label>
        Агент
        <select value={agent} onChange={(e) => setAgent(e.target.value)}>
          {dynamicAgents.map((name) => <option key={name} value={name}>{name}</option>)}
        </select>
      </label>
      <form className="task-form" onSubmit={(e) => { e.preventDefault(); setTaskId(draftId.trim()); }}>
        <input aria-label="task id" placeholder="task uuid" value={draftId} onChange={(e) => setDraftId(e.target.value)} />
        <button type="submit">Привязать</button>
      </form>
      <div className="filters" aria-label="фильтр действий">
        {FILTERS.map((name) => <button type="button" key={name} aria-current={filter === name ? "true" : undefined} onClick={() => setFilter(name)}>{name}</button>)}
      </div>
      <ul className="stream" aria-label="поток действий">
        {visible.length === 0 && <li className="muted">{loading ? "Загрузка истории…" : "Нет кадров для этого фильтра"}</li>}
        {visible.slice(-60).map((frame, i) => (
          <li key={i}>
            <details className="step-card">
              <summary>
                <code>{String(frame.type ?? frame.kind ?? "frame")}</code>
                <span className="muted">{String(frame.agent ?? "root")}</span>
              </summary>
              <pre>{JSON.stringify(frame, null, 2).slice(0, 600)}</pre>
            </details>
          </li>
        ))}
      </ul>
      <form className="steer-form" onSubmit={(e) => {
        e.preventDefault();
        if (!text.trim()) return;
        const value = text;
        setText("");
        void steer(value);
      }}>
        <textarea aria-label="steer директива" rows={2} value={text} onChange={(e) => setText(e.target.value)} />
        <div className="row-actions">
          <button type="submit" disabled={loading || !text.trim()}>Steer</button>
          <button type="button" disabled={loading || !taskId} onClick={() => void cancelTask()}>Отменить</button>
        </div>
        {steerStatus !== "idle" && <small role="status">steer: {steerStatus}</small>}
        {cancelStatus !== "idle" && <small role="status">cancel: {cancelStatus}</small>}
      </form>
    </aside>
  );
}
