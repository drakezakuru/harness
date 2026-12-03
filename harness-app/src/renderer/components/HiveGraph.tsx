import { useId, useState } from "react";
import { ChevronLeft, ChevronRight, ListOrdered, Waypoints } from "lucide-react";
import { useI18n } from "../i18n";
import type { StudioMessage, StudioThread } from "../studio";

const roles = {
  user: ["Request", "Запрос"], assistant: ["Reply", "Ответ"], tool: ["Tool step", "Шаг инструмента"],
  thought: ["Thought", "Размышление"], card: ["Card", "Карточка"],
} as const satisfies Record<StudioMessage["role"], readonly [string, string]>;
export function roleName(role: StudioMessage["role"], t: ReturnType<typeof useI18n>["t"]) {
  const [en, ru] = roles[role];
  return t(en, ru);
}
const EVENT_WINDOW = 24;

// Attribution is optional; an edge means “next in this thread”, never a dependency or a dispatch.
export default function HiveGraph({ thread }: { thread: StudioThread }) {
  const { t } = useI18n();
  const { messages } = thread;
  const [cursor, setCursor] = useState<number | null>(null);
  const [picked, setPicked] = useState<number | null>(null);
  const end = Math.min(cursor ?? messages.length, messages.length);
  const start = Math.max(0, end - EVENT_WINDOW);
  const events = messages.slice(start, end);
  const selected = picked !== null && picked > start && picked <= end ? picked : null;
  const detail = selected !== null ? messages[selected - 1] : undefined;
  const title = useId();
  function authoredRole(msg: StudioMessage) {
    const role = roleName(msg.role, t);
    return msg.agent ? `${msg.agent} · ${role}` : role;
  }
  function move(value: number) {
    setCursor(value >= messages.length ? null : Math.max(0, value));
    setPicked(null);
  }
  const point = (i: number) => ({ x: 28 + (Math.floor(i / 4) % 2 ? 3 - i % 4 : i % 4) * 62, y: 27 + Math.floor(i / 4) * 46 });
  return <section className="si-hive" aria-labelledby={title}>
    <div className="si-section-head"><Waypoints size={16} /><h3 id={title}>{t("Message timeline", "Хронология сообщений")}</h3><span className="si-count">{messages.length}</span></div>
    <p className="si-caption">{t("A line connects consecutive messages in the thread. It does not show a dependency between agents.", "Линии соединяют соседние сообщения в треде, а не показывают зависимости между агентами.")}</p>
    <div className="si-graph-shell">
      <div className="si-graph-caption"><span>{t("THREAD REPLAY", "ПОВТОР ТРЕДА")}</span><strong>#{end} <small>/ {messages.length}</small></strong></div>
      {events.length ? <svg className="si-graph" role="group" aria-label={t("Timeline graph", "Граф хронологии")} viewBox={`0 0 242 ${54 + (Math.ceil(events.length / 4) - 1) * 46}`}>
        {events.slice(1).map((_, i) => <line key={i} x1={point(i).x} y1={point(i).y} x2={point(i + 1).x} y2={point(i + 1).y} />)}
        {events.map((event, i) => { const seq = start + i + 1, { x, y } = point(i); return <g className="si-node" key={event.id} role="button" tabIndex={0}
          aria-label={`#${seq} · ${authoredRole(event)}`} aria-pressed={selected === seq} transform={`translate(${x} ${y})`}
          onClick={() => setPicked(seq)} onKeyDown={e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setPicked(seq); } }}>
          <circle r="17" /><circle className="si-node-inner" r="12" /><text textAnchor="middle" dy=".35em">{seq}</text>
          {event.agent && <text className="si-node-author" textAnchor="middle" y="24">{Array.from(event.agent).slice(0, 9).join("")}</text>}
        </g>; })}
      </svg> : <p className="si-placeholder">{messages.length ? t("Start of the timeline. Move the slider to see the first event.", "Начало хронологии. Сдвиньте ползунок, чтобы увидеть первое событие.") : t("No messages in this thread yet.", "В треде ещё нет сообщений.")}</p>}
      <div className="si-replay-controls">
        <button type="button" className="si-icon" aria-label={t("Previous event", "Предыдущее событие")} disabled={!end} onClick={() => move(end - 1)}><ChevronLeft size={16} /></button>
        <input type="range" min="0" max={messages.length} step="1" value={end} disabled={!messages.length} aria-label={t("Replay position", "Позиция повтора")} aria-valuetext={t(`Event ${end} of ${messages.length}`, `Событие ${end} из ${messages.length}`)} onChange={e => move(Number(e.target.value))} />
        <button type="button" className="si-icon" aria-label={t("Next event", "Следующее событие")} disabled={end === messages.length} onClick={() => move(end + 1)}><ChevronRight size={16} /></button>
      </div>
    </div>
    {detail && <div className="si-detail" aria-live="polite"><strong>#{selected} · {authoredRole(detail)}</strong><p>{detail.text}</p></div>}
    <div className="si-section-head"><ListOrdered size={15} /><h3>{t("Events", "События")}</h3><small>{end ? `${start + 1}–${end}` : "0"} / {messages.length}</small></div>
    <ol className="si-events" aria-label={t("Thread timeline", "Хронология треда")} start={start + 1}>{events.map((msg, i) => <li key={msg.id}>
      <span className="si-seq">#{start + i + 1}</span><div><small>{authoredRole(msg)}</small><p>{msg.text}</p></div>
    </li>)}</ol>
    {start > 0 && <p className="si-caption">{t(`Showing the last ${EVENT_WINDOW} messages up to the cursor. Move it left to see earlier messages.`, `Показаны последние ${EVENT_WINDOW} сообщения до текущей позиции. Сдвиньте ползунок влево, чтобы увидеть предыдущие.`)}</p>}
  </section>;
}
