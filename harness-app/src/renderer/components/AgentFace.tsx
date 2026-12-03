import type { ReactNode } from "react";
import { useI18n } from "../i18n";

const eyes: Record<string, ReactNode> = {
  idle: <><rect x="5.6" y="7" width="2.6" height="5.4" rx="1.3" /><rect x="11.8" y="7" width="2.6" height="5.4" rx="1.3" /></>,
  running: <path d="M4.9 7.1 8.8 8.6v2.2a1.45 1.45 0 0 1-2.9 0V9.2l-1-.4Zm10.2 0-3.9 1.5v2.2a1.45 1.45 0 0 0 2.9 0V9.2l1-.4Z" />,
  waiting: <><circle cx="5.7" cy="10" r="1.2" /><circle cx="10" cy="10" r="1.2" /><circle cx="14.3" cy="10" r="1.2" /></>,
  done: <path d="M4.6 10.6q1.8-4.4 3.6 0m3.6 0q1.8-4.4 3.6 0" fill="none" stroke="currentColor" strokeWidth="1.85" strokeLinecap="round" />,
  failed: <path d="M4.6 8.7q1.8 4.4 3.6 0m3.6 0q1.8 4.4 3.6 0" fill="none" stroke="currentColor" strokeWidth="1.85" strokeLinecap="round" />,
};
const labels: Record<string, [string, string]> = {
  idle: ["idle", "свободен"], running: ["running", "работает"], waiting: ["waiting", "ожидает"],
  done: ["finished", "завершил работу"], failed: ["failed", "ошибка"], stopped: ["stopped", "остановлен"],
};

export default function AgentFace({ name, status = "idle", size = 20, decorative = false, className = "" }: {
  name: string; status?: string; size?: number; decorative?: boolean; className?: string;
}) {
  const { t } = useI18n();
  let hash = 0;
  for (let i = 0; i < name.length; i++) hash = (hash * 31 + name.charCodeAt(i)) % 360;
  const state = Object.hasOwn(labels, status) ? status : "idle";
  const badge = state === "done" ? "--success" : state === "failed" ? "--destructive" : state === "stopped" ? "--fg-muted" : null;
  return <svg className={`st-agent-face ${className}`} data-state={state} width={size} height={size} viewBox="0 0 20 20" focusable="false"
    role={decorative ? undefined : "img"} aria-label={decorative ? undefined : `${name} · ${t(...labels[state]!)}`} aria-hidden={decorative || undefined}>
    <rect width="20" height="20" rx="7" fill={`var(--agent-${hash % 9})`} />
    <g color="var(--agent-eye)" fill="currentColor">{eyes[state] ?? eyes.idle}</g>
    {badge && <g transform="translate(3.8 16.2)">
      <circle r="4.55" fill={`var(${badge})`} stroke="var(--bg-canvas)" strokeWidth="1.2" />
      {state === "done" ? <path d="m-2 0 1.25 1.4L2-1.55" fill="none" stroke="var(--agent-badge-ink)" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
        : state === "failed" ? <path d="M0-2v2M0 1.6v.1" stroke="var(--agent-badge-ink)" strokeWidth="1.55" strokeLinecap="round" />
          : <rect x="-1.6" y="-1.6" width="3.2" height="3.2" rx=".4" fill="var(--agent-badge-ink)" />}
    </g>}
  </svg>;
}
