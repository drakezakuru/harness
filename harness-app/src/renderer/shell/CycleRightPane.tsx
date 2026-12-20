import { useEffect, useState } from "react";
import Icon from "../components/icons";
import { useI18n } from "../i18n";
import type { CycleDiffEntry, CycleRunSnapshot } from "../cycle/types";
import { isTerminalCycle } from "../cycle/reducer";
import { useOptionalCycle } from "../cycle/store";
import { CycleInspectorPanel } from "../cycle/components/CyclePanel";
import RewindTimeline from "../cycle/components/RewindTimeline";
import { useStudio } from "../studio";
import { cycleAgentFromTab, cycleIdFromTab, cycleTabId } from "./cycleTabs";
import SwarmMonitorCard from "./SwarmMonitorCard";
import CodeReviewPanel from "./CodeReviewPanel";
import { notifyAttention, shouldNotifyTransition } from "./attentionNotify";
import "../styles/inspectors.css";

function asEntries(value: unknown): CycleDiffEntry[] {
  if (!Array.isArray(value)) throw new Error("Invalid cycle diff response.");
  const rows = value.filter((item): item is Record<string, unknown> => Boolean(item && typeof item === "object" && !Array.isArray(item)));
  if (rows.length !== value.length || rows.some(row => typeof row.path !== "string" || typeof row.status !== "string")) {
    throw new Error("Invalid cycle diff entries.");
  }
  return rows.map(row => ({ path: row.path as string, status: row.status as string,
    ...(typeof row.reason === "string" ? { reason: row.reason } : {}),
    ...(typeof row.rollback_status === "string" ? { rollbackStatus: row.rollback_status } : {}) }));
}

export function CycleDiffTab({ run }: { run: CycleRunSnapshot }) {
  const cycle = useOptionalCycle();
  const { t } = useI18n();
  const [entries, setEntries] = useState<CycleDiffEntry[] | null>(run.cycleDiff ?? null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    if (cycle?.engineMode === "fake") {
      setEntries((run.fileChanges ?? []).map(file => ({ path: file.path, status: file.status })));
      return;
    }
    if (!cycle?.client) { setEntries([]); return; }
    let live = true;
    setLoading(true); setError(null);
    void cycle.client.invokeFrame("cycle.diff", { cycle: run.cycle }, run.folderId).then(frame => {
      const data = asEntries(frame.entries);
      if (frame.cycle !== run.cycle) throw new Error("Cycle diff belongs to a different run.");
      if (!live) return;
      setEntries(data);
      cycle.updateCycleDiff(run.cycle, data);
    }).catch(reason => {
      if (live) setError(reason instanceof Error ? reason.message : String(reason));
    }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [cycle?.client, cycle?.engineMode, run.cycle, run.folderId]);

  return <section className="si-view si-cycle-view" aria-label={t("Cycle file changes", "Изменения файлов цикла")}>
    <div className="si-kicker"><Icon name="file" size={14} />{t("CYCLE DIFF", "ИЗМЕНЕНИЯ ЦИКЛА")}</div>
    <h2>{t("Changed files", "Изменённые файлы")}</h2>
    <p className="si-lead">{t("Paths and change status from the cycle write journal. Line-level patch text is not available from this artifact.", "Пути и статусы изменений из журнала записей цикла. Текст построчного diff этим артефактом не предоставляется.")}</p>
    {loading && <p role="status">{t("Loading cycle changes…", "Загрузка изменений цикла…")}</p>}
    {error && <p role="alert">{error}</p>}
    {entries && (entries.length ? <ul className="si-cycle-files">{entries.map(item => <li key={item.path}>
      <Icon name="file" size={14} /><code>{item.path}</code><span className="si-count">{item.status}</span>
      {item.reason && <small>{item.reason}</small>}
    </li>)}</ul> : <div className="si-empty"><strong>{t("No cycle file changes reported.", "Изменения файлов цикла не зарегистрированы.")}</strong></div>)}
  </section>;
}

export function CyclePlanTab({ run }: { run: CycleRunSnapshot }) {
  const { t } = useI18n();
  const plan = run.pendingPlan ?? run.plan;
  return <section className="si-view si-cycle-view" aria-label={t("Cycle plan", "План цикла")}>
    <div className="si-kicker"><Icon name="list" size={14} />{t("CYCLE PLAN", "ПЛАН ЦИКЛА")}</div>
    <h2>{t("Plan", "План")}</h2>
    {!plan ? <div className="si-empty"><strong>{t("No cycle plan is available.", "План цикла недоступен.")}</strong></div> : <>
      <div className="si-feature"><h3>{plan.summary}</h3>
        {plan.files_planned.length > 0 && <><div className="si-section-head"><h3>{t("Planned files", "Планируемые файлы")}</h3><span className="si-count">{plan.files_planned.length}</span></div>
          <ul className="si-cycle-files">{plan.files_planned.map(path => <li key={path}><Icon name="file" size={14} /><code>{path}</code></li>)}</ul></>}
        {plan.risks && plan.risks.length > 0 && <><div className="si-section-head"><h3>{t("Risks", "Риски")}</h3></div><ul className="si-cycle-files">{plan.risks.map((risk, i) => <li key={`${i}:${risk}`}>{risk}</li>)}</ul></>}
      </div>
    </>}
  </section>;
}

export default function CycleRightPane() {
  const studio = useStudio();
  const cycle = useOptionalCycle();
  const { t } = useI18n();
  const tab = studio.tab;
  const [search, setSearch] = useState("");
  const [fullWidth, setFullWidth] = useState(false);
  const [followAgent, setFollowAgent] = useState(false);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [prevAttentionState, setPrevAttentionState] = useState<string | null>(null);
  const tabCycle = tab ? cycleIdFromTab(tab, "cycle-status") ?? cycleIdFromTab(tab, "cycle-plan") ?? cycleIdFromTab(tab, "cycle-diff") ?? cycleIdFromTab(tab, "cycle-rewind") ?? cycleAgentFromTab(tab)?.cycleId ?? null : null;
  const legacyAgent = tab ? cycleAgentFromTab(tab) : null;
  const folderRuns = cycle?.runs.filter(item => !studio.folderId || item.folderId === studio.folderId) ?? [];
  const run = tabCycle ? cycle?.runs.find(item => item.cycle === tabCycle) ?? null
    : legacyAgent ? folderRuns.find(item => item.subagents.some(child => child.child_id === legacyAgent.childId)) ?? null
      : folderRuns.find(item => !isTerminalCycle(item.state)) ?? folderRuns[0] ?? null;
  const selectedRunUnavailable = Boolean(tabCycle && !run);
  const query = search.trim().toLocaleLowerCase();
  const open = studio.tabs.filter(item => !query || tabLabel(item, cycle?.runs, t).toLocaleLowerCase().includes(query));
  const closed = studio.closedTabs.filter(item => !studio.tabs.includes(item) && (!query || tabLabel(item, cycle?.runs, t).toLocaleLowerCase().includes(query)));
  const label = (id: typeof studio.tabs[number]) => tabLabel(id, cycle?.runs, t);
  if (selectedRunUnavailable) return <aside className="si-pane" aria-label={t("Studio inspector", "Инспектор студии")}>
    <header className="si-tabs-head"><label className="si-tab-search"><Icon name="search" size={14} /><input type="search" value={search} onChange={event => setSearch(event.currentTarget.value)} placeholder={t("Search tabs…", "Поиск вкладок…")} aria-label={t("Search tabs", "Поиск вкладок")} /></label>
      <nav className="si-tabs" aria-label={t("Open tabs", "Открытые вкладки")}>{open.map(id => <span className={`si-tab-group${tab === id ? " si-active" : ""}`} key={id}><button type="button" aria-current={tab === id ? "page" : undefined} title={label(id)} onClick={() => studio.openTab(id)}>{label(id)}</button><button type="button" className="si-tab-close" aria-label={t(`Close ${label(id)}`, `Закрыть вкладку «${label(id)}»`)} onClick={() => studio.closeTab(id)}><Icon name="x" size={12} /></button></span>)}</nav>
      <button type="button" className="si-icon" aria-label={t("Hide inspector", "Скрыть инспектор")} title={t("Hide inspector", "Скрыть инспектор")} onClick={studio.hidePane}><Icon name="x" size={15} /></button>
    </header><p className="si-caption" role="status">{t("This cycle is no longer available in the current session.", "Этот цикл больше недоступен в текущей сессии.")}</p>
  </aside>;
  if (!run) return null;
  const parsedAgent = tab ? cycleAgentFromTab(tab) : null;
  const child = parsedAgent ? run.subagents.find(item => item.child_id === parsedAgent.childId) : null;
  const liveCanRewind = cycle?.engineMode === "fake" ? run.rewindPoints.length > 0 : Boolean(cycle?.client && isTerminalCycle(run.state));
  const canRewind = liveCanRewind && !(cycle?.engineMode === "real" && !isTerminalCycle(run.state));
  const rewindLabel = t("Open cycle rewind", "Открыть откат цикла");
  const openFindingsCount = run.findings.filter((f) => f.status === "open").length;
  const attentionNow = run
    ? run.pendingPermission
      ? "permission_ask"
      : run.state === "crashed"
        ? "crash_recovery"
        : isTerminalCycle(run.state)
          ? "done"
          : run.state
    : null;
  useEffect(() => {
    if (!run || !attentionNow || prevAttentionState === attentionNow) return;
    if (shouldNotifyTransition(prevAttentionState, attentionNow)) {
      notifyAttention(attentionNow, run.goal, () => studio.openTab(cycleTabId("cycle-status", run.cycle)));
    }
    setPrevAttentionState(attentionNow);
  }, [attentionNow, prevAttentionState, run, studio]);

  return <aside className={`si-pane${fullWidth ? " si-pane-full" : ""}`} aria-label={t("Studio inspector", "Инспектор студии")} onWheel={() => { if (followAgent) setFollowAgent(false); }}>
    <header className="si-tabs-head">
      <label className="si-tab-search"><Icon name="search" size={14} /><input type="search" value={search} onChange={event => setSearch(event.currentTarget.value)} placeholder={t("Search tabs…", "Поиск вкладок…")} aria-label={t("Search tabs", "Поиск вкладок")} /></label>
      <nav className="si-tabs" aria-label={t("Open tabs", "Открытые вкладки")}>{open.map(id => <span className={`si-tab-group${tab === id ? " si-active" : ""}`} key={id}>
        <button type="button" aria-current={tab === id ? "page" : undefined} title={label(id)} onClick={() => studio.openTab(id)}>{label(id)}</button>
        <button type="button" className="si-tab-close" aria-label={t(`Close ${label(id)}`, `Закрыть вкладку «${label(id)}»`)} onClick={() => studio.closeTab(id)}><Icon name="x" size={12} /></button>
      </span>)}</nav>
      <button type="button" className="si-icon" aria-pressed={fullWidth} aria-label={fullWidth ? t("Exit full width", "Свернуть ширину") : t("Expand full width", "Развернуть на всю ширину")} title={fullWidth ? t("Exit full width", "Свернуть ширину") : t("Expand full width", "Развернуть на всю ширину")} onClick={() => setFullWidth(v => !v)}>
        <Icon name="layers" size={15} />
      </button>
      <button type="button" className="si-icon" aria-pressed={reviewOpen} aria-label={t("Code review", "Код-ревью")} title={t("Code review", "Код-ревью")} onClick={() => setReviewOpen(v => !v)}>
        <Icon name="check" size={15} />
      </button>
      <button type="button" className="si-icon" aria-label={t("Open cycle details", "Открыть детали цикла")} title={openFindingsCount > 0 ? t(`Open cycle details (${openFindingsCount} findings)`, `Открыть детали цикла (${openFindingsCount} находок)`) : t("Open cycle details", "Открыть детали цикла")} onClick={() => studio.openTab(cycleTabId("cycle-status", run.cycle))}>
        <Icon name="pulse" size={15} />
        {openFindingsCount > 0 && <span className="si-count" aria-hidden="true">{openFindingsCount}</span>}
      </button>
      <button type="button" className="si-icon" aria-label={rewindLabel} title={rewindLabel} disabled={!canRewind} onClick={() => studio.openTab(cycleTabId("cycle-rewind", run.cycle))}><Icon name="undo" size={15} /></button>
      <button type="button" className="si-icon" aria-label={t("Hide inspector", "Скрыть инспектор")} title={t("Hide inspector", "Скрыть инспектор")} onClick={studio.hidePane}><Icon name="x" size={15} /></button>
    </header>
    {reviewOpen && (
      <CodeReviewPanel
        findings={run.findings.map((f) => ({
          id: f.finding_id,
          tag: f.severity === "high" || f.severity === "critical" ? "security" : "bug",
          path: f.file ?? undefined,
          message: f.title,
        }))}
        onFixSelected={(_selected, prompt) => {
          studio.setDraft(prompt);
        }}
      />
    )}
    {run.subagents.length > 0 && (
      <SwarmMonitorCard
        headline={run.goal}
        workers={run.subagents.map((c) => ({ name: c.role, state: c.state }))}
        metrics={{
          runs: folderRuns.length,
          acceptedPatches: run.cycleDiff?.length ?? run.fileChanges?.length ?? 0,
          elapsedSec: 0,
          steps: run.steps.length,
        }}
        followAgent={followAgent}
        onToggleFollow={() => setFollowAgent((v) => !v)}
      />
    )}
    {folderRuns.length > 1 && <div className="si-cycle-switch">
      <label>
        <span className="sr-only">{t("Switch cycle", "Переключить цикл")}</span>
        <select value={run.cycle} onChange={event => studio.openTab(cycleTabId("cycle-status", event.currentTarget.value))}>
          {folderRuns.map(item => <option key={item.cycle} value={item.cycle}>
            {`${item.state} · ${item.goal.slice(0, 60)}${item.goal.length > 60 ? "…" : ""}`}
          </option>)}
        </select>
      </label>
    </div>}
    {closed.length > 0 && <details className="si-closed-tabs"><summary>{t("Recently closed", "Недавно закрытые")}</summary>
      {closed.map(id => <button key={id} type="button" onClick={() => studio.reopenTab(id)}>{label(id)}</button>)}
    </details>}
    {!selectedRunUnavailable && open.length === 0 && <p className="si-caption">{t("No matching tabs", "Вкладки не найдены")}</p>}
    <p className="si-caption si-run-context" title={run.goal}>{t(`Cycle · ${run.folderName || run.folderId} · ${run.goal}`, `Цикл · ${run.folderName || run.folderId} · ${run.goal}`)}</p>
    {selectedRunUnavailable ? <p className="si-caption" role="status">{t("This cycle is no longer available in the current session.", "Этот цикл больше недоступен в текущей сессии.")}</p>
      : tab && tabCycle && tab.startsWith("cycle-status:") && tabKind(tab) === "cycle-status" ? <div className="si-scroll" role="region" aria-label={label(tab)}><section className="si-view si-cycle-view"><CycleInspectorPanel /></section></div>
      : tab && tabCycle && tab.startsWith("cycle-plan:") && tabKind(tab) === "cycle-plan" ? <div className="si-scroll" role="region" aria-label={label(tab)}><CyclePlanTab run={run} /></div>
        : tab && tabCycle && tab.startsWith("cycle-diff:") && tabKind(tab) === "cycle-diff" ? <div className="si-scroll" role="region" aria-label={label(tab)}><CycleDiffTab key={run.cycle} run={run} /></div>
          : tab && tabCycle && tab.startsWith("cycle-rewind:") && tabKind(tab) === "cycle-rewind" ? <div className="si-scroll" role="region" aria-label={label(tab)}><section className="si-view"><RewindTimeline scope={run} /></section></div>
      : tab && parsedAgent?.cycleId && child ? <div className="si-scroll" role="region" aria-label={label(tab)}><CycleAgentTab key={`${run.cycle}:${child.child_id}`} child={child} run={run} /></div>
              : tab && !tabCycle && (tab === "cycle-status" || tab === "cycle-plan" || tab === "cycle-diff" || tab === "cycle-rewind" || (parsedAgent && !parsedAgent.cycleId)) ? <div className="si-scroll" role="region" aria-label={label(tab)}>{tab === "cycle-status" ? <section className="si-view si-cycle-view"><CycleInspectorPanel /></section> : tab === "cycle-plan" ? <CyclePlanTab run={run} /> : tab === "cycle-diff" ? <CycleDiffTab key={run.cycle} run={run} /> : tab === "cycle-rewind" ? <section className="si-view"><RewindTimeline scope={run} /></section> : child ? <CycleAgentTab key={child.child_id} child={child} run={run} /> : null}</div>
                : tab ? <div className="si-scroll" role="region" aria-label={label(tab)}><p className="si-caption">{t("Select a cycle tab to inspect this run.", "Выберите вкладку цикла для просмотра запуска.")}</p></div> : null}
  </aside>;
}

function tabKind(tab: string) {
  if (tab === "cycle-status" || cycleIdFromTab(tab, "cycle-status")) return "cycle-status";
  if (tab === "cycle-plan" || cycleIdFromTab(tab, "cycle-plan")) return "cycle-plan";
  if (tab === "cycle-diff" || cycleIdFromTab(tab, "cycle-diff")) return "cycle-diff";
  if (tab === "cycle-rewind" || cycleIdFromTab(tab, "cycle-rewind")) return "cycle-rewind";
  return null;
}

function tabLabel(id: string, runs: CycleRunSnapshot[] | undefined, t: (en: string, ru: string) => string) {
  const cycleId = cycleIdFromTab(id, "cycle-status") ?? cycleIdFromTab(id, "cycle-plan") ?? cycleIdFromTab(id, "cycle-diff") ?? cycleIdFromTab(id, "cycle-rewind") ?? cycleAgentFromTab(id)?.cycleId;
  const run = cycleId ? runs?.find(item => item.cycle === cycleId) : runs?.find(item => item.subagents.some(child => child.child_id === cycleAgentFromTab(id)?.childId));
  const kind = tabKind(id);
  if (kind === "cycle-status") return t("Cycle", "Цикл");
  if (kind === "cycle-plan" || id === "plan") return t("Plan", "План");
  if (kind === "cycle-diff" || id === "diff") return t("Diff", "Изменения");
  if (kind === "cycle-rewind") return t("Rewind", "Откат");
  const agent = cycleAgentFromTab(id);
  if (agent) return run?.subagents.find(item => item.child_id === agent.childId)?.role ?? t("Subagent", "Субагент");
  if (id.startsWith("agent:")) return id.slice(6);
  if (id === "swarm") return t("Subagents", "Субагенты");
  if (id === "review") return t("Materials", "Материалы");
  return t("Tab", "Вкладка");
}

function CycleAgentTab({ child, run }: { child: CycleRunSnapshot["subagents"][number]; run: CycleRunSnapshot }) {
  const { t } = useI18n();
  return <section className="si-view si-cycle-view" aria-label={t("Cycle subagent", "Субагент цикла")}>
    <div className="si-kicker">{t("CYCLE SUBAGENT", "СУБАГЕНТ ЦИКЛА")}</div>
    <div className="si-agent-title"><div><h2>{child.role}</h2><small>{child.state === "running" ? t("Working", "В работе") : child.state}</small></div></div>
    <div className="si-feature"><strong>{t("Task", "Задание")}</strong><p>{child.goal}</p></div>
    {child.model && <p className="si-lead">{t("Model", "Модель")}: {child.model} · {run.permission === "read_only" ? t("read-only", "только чтение") : t("workspace access", "доступ к рабочей папке")}</p>}
    <ol className="si-events" aria-label={t("Subagent activity", "Активность субагента")}>
      {child.steps.map((step, index) => <li key={`${index}:${step.label}`}><div><small>{step.kind}</small><p>{step.label}{step.detail ? ` · ${step.detail}` : ""}</p></div></li>)}
    </ol>
    {child.summary && <p className="si-feature">{child.summary}</p>}
  </section>;
}
