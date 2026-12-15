import { useCallback, useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { ArrowUp, BookOpen, ChevronDown, FileDiff, Folder, Layers2, ListChecks, NotebookPen, Plus, ShieldCheck, Square } from "lucide-react";
import { useStudio } from "../studio";
import { localModelLabel, useI18n, useMessage } from "../i18n";
import { permissionLabel, PERMISSION_MODES, type PermissionMode } from "../../shared/permissions";
import { parseBtwCommand, useOptionalBtw } from "../components/BtwPopover";
import TranscriptExport from "../components/transcriptExport";
import { parseCycleTrigger, useOptionalCycle } from "../cycle/store";
import { useQualityShift } from "../quality/useQualityShift";
import { chatCount } from "./chatCounts";
import { useEscapeLayer } from "./escapeLayers";

export default function Composer() {
  const { thread, draft, setDraft, submit, stop, model, models, setModel, permissionMode, setPermissionMode, folderName, folderId, openTab, openExample, native } = useStudio();
  const { language, t } = useI18n();
  const message = useMessage();
  const quality = useQualityShift();
  const cycle = useOptionalCycle();
  const btw = useOptionalBtw();
  const input = useRef<HTMLTextAreaElement>(null), menu = useRef<HTMLDetailsElement>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const closeMenu = useCallback(() => {
    if (menu.current) menu.current.open = false;
    setMenuOpen(false);
    menu.current?.querySelector("summary")?.focus();
  }, []);
  useEscapeLayer("composer-menu", menuOpen, closeMenu);
  const running = !!thread?.running;
  const realTarget = cycle?.engineMode === "real" && cycle.midCycleLocked && folderId && cycle.activeCycle?.folderId === folderId ? cycle.activeCycle : null;
  const canSteer = realTarget && !["starting", "recovering", "stopping"].includes(realTarget.state);
  const [steering, setSteering] = useState(false);
  const steeringRef = useRef(false);
  const draftContext = `${folderId ?? ""}/${thread?.id ?? ""}`;
  const latestDraft = useRef({ text: draft, context: draftContext });
  latestDraft.current = { text: draft, context: draftContext };
  const validation = useId(), value = draft.trim(), tooLong = value.length > 20000;
  useLayoutEffect(() => {
    const el = input.current; if (!el) return;
    const fit = () => { el.style.height = "auto"; el.style.height = `${el.scrollHeight}px`; };
    fit();
    if (typeof ResizeObserver === "undefined") return;
    let width = el.clientWidth;
    const observer = new ResizeObserver(() => { if (width !== el.clientWidth) { width = el.clientWidth; fit(); } });
    observer.observe(el); return () => observer.disconnect();
  }, [draft]);
  function send() {
    if (!value || tooLong || steeringRef.current) return;
    const btwQuestion = parseBtwCommand(value);
    if (btwQuestion !== null && btw) {
      setDraft("");
      input.current?.focus();
      if (realTarget && cycle && btwQuestion.trim()) {
        void cycle.askBtw(realTarget.cycle, btwQuestion).then(
          answer => { if (latestDraft.current.context === draftContext) btw.ask(btwQuestion, answer); },
          () => { if (latestDraft.current.context === draftContext) btw.ask(btwQuestion, t("Side question unavailable.", "Не удалось ответить на побочный вопрос.")); },
        );
      } else {
        btw.ask(btwQuestion);
      }
      return;
    }
    if (realTarget) {
      if (!canSteer || !cycle) return;
      steeringRef.current = true;
      setSteering(true);
      const sentDraft = draft;
      void cycle.steerCycle(realTarget.cycle, value).then(ok => {
        if (ok && latestDraft.current.text === sentDraft && latestDraft.current.context === draftContext) setDraft("");
      }).finally(() => { steeringRef.current = false; setSteering(false); });
      return;
    }
    const cycleGoal = parseCycleTrigger(value);
    if (cycle && (cycle.engineMode === "real" || cycleGoal !== null)) {
      cycle.openStartCard({ goal: cycleGoal ?? value, currentPermission: permissionMode });
      setDraft("");
      return;
    }
    if (quality.requestCommand(value)) { setDraft(""); return; }
    // W045-12 (Q3): Send with a task opens Start cycle with the goal filled in.
    // A running local simulation keeps its steer semantics; notes live in the + menu.
    if (cycle && !running) {
      cycle.openStartCard({ goal: value, currentPermission: permissionMode });
      setDraft("");
      return;
    }
    submit(value, "composer"); input.current?.focus();
  }
  function saveNote() {
    if (!value || tooLong) return;
    submit(value, "composer"); input.current?.focus();
  }
  function onKey(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key !== "Enter" || e.shiftKey || e.altKey || e.ctrlKey || e.metaKey || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
    e.preventDefault(); if (!e.repeat) send();
  }
  function menuAction(action: () => void) {
    if (menu.current) menu.current.open = false;
    setMenuOpen(false);
    menu.current?.querySelector("summary")?.focus(); action();
  }
  const count = thread?.messages.length ?? 0, messages = chatCount(language, count, "message");
  const extra = tooLong ? chatCount(language, value.length - 20000, "character") : "";
  const sendLabel = running || realTarget ? t("Steer", "Уточнить") : t("Send", "Отправить");
  const actionsLabel = t("Local actions", "Локальные действия");
  return <div className="hc-composer">
    <textarea ref={input} aria-label={t("Message", "Сообщение")} aria-invalid={tooLong || undefined} aria-describedby={tooLong ? validation : undefined} rows={2} value={draft} onKeyDown={onKey} onChange={e => setDraft(e.target.value)}
      placeholder={realTarget ? t("Send guidance to this cycle…", "Уточните задачу для этого цикла…") : running ? t("Keep typing to steer this local run…", "Уточните задачу, пока идёт локальная симуляция…") : t("Describe a task, or ask a question…", "Опишите задачу или задайте вопрос…")} />
    {tooLong && <p className="hc-validation" id={validation} role="status">{t(`Remove ${extra}. The limit is 20,000 characters.`, `Сократите сообщение на ${extra}. Максимум — 20 000 символов.`)}</p>}
    <div className="hc-composer-bar">
      <div className="hc-composer-tools">
        <details className="hc-plus" ref={menu}
          onToggle={e => setMenuOpen(e.currentTarget.open)}
          onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget)) { e.currentTarget.open = false; setMenuOpen(false); } }}
          onKeyDown={e => { if (e.key === "Escape" && menu.current?.open) { e.preventDefault(); e.stopPropagation(); menuAction(() => {}); } }}>
          <summary aria-label={actionsLabel} title={actionsLabel}><Plus size={17} aria-hidden="true" /></summary>
          <div className="hc-menu"><span className="hc-menu-folder"><Folder size={13} />{folderName || t("No folder selected", "Папка не выбрана")}</span>
            <button type="button" disabled={!value || tooLong || Boolean(realTarget)} title={message("composerNoteTitle")} onClick={() => menuAction(saveNote)}><NotebookPen size={15} aria-hidden="true" />{message("composerNote")}</button>
            <button type="button" onClick={() => menuAction(() => openTab("diff"))}><FileDiff size={15} />{t("View change preview", "Предпросмотр изменений")}</button>
            <button type="button" onClick={() => menuAction(openExample)}><BookOpen size={15} />{t("Open example thread", "Открыть пример треда")}</button>
            {thread && count > 0 && <TranscriptExport key={thread.id} thread={thread} native={native} menuAction={menuAction} />}
            <button type="button" onClick={() => menuAction(quality.revealReview)}><ListChecks size={15} aria-hidden="true" />{t("Local QA review", "Локальная QA-проверка")}</button>
          </div>
        </details>
        <span className="hc-tools-line" aria-hidden="true" />
        <label className="hc-policy" title={t(`Permission mode: ${permissionLabel(permissionMode, language)}`, `Режим разрешений: ${permissionLabel(permissionMode, language)}`)}>
          <ShieldCheck size={15} aria-hidden="true" />
          <select aria-label={t("Permission mode", "Режим разрешений")} disabled={Boolean(cycle?.midCycleLocked)} value={permissionMode} onChange={e => setPermissionMode?.(e.target.value as PermissionMode)}>
            {PERMISSION_MODES.map(m => <option key={m} value={m}>{permissionLabel(m, language)}</option>)}
          </select>
        </label>
        <span className="hc-context" title={t(`Context: ${messages} in this thread`, `В контексте треда: ${messages}`)}><Layers2 size={14} aria-hidden="true" /><span aria-hidden="true">{count}</span><span className="hc-sr">{t(`${messages} in context`, `В контексте: ${messages}`)}</span></span>
        <label className="hc-model" title={t("Local display model · no provider is contacted", "Локальная модель для примера. Запросы провайдеру не отправляются.")}><select aria-label={t("Local model", "Локальная модель")} value={model} onChange={e => setModel(e.target.value)}>
          {(models.includes(model) ? models : [model, ...models]).map(name => <option value={name} key={name}>{name ? localModelLabel(name, t) : t("Local", "Локальная")}</option>)}
        </select><ChevronDown size={12} aria-hidden="true" /></label>
      </div>
      <div className="hc-send-group">
        {cycle && (
          <button
            type="button"
            className="hc-cycle"
            disabled={Boolean(realTarget)}
            aria-label={t("Cycle", "Цикл")}
            onClick={() => cycle.openStartCard({ goal: value, currentPermission: permissionMode })}
          >
            {t("Cycle", "Цикл")}
          </button>
        )}
        {realTarget && cycle && <button type="button" className="hc-cycle" disabled={!value || tooLong || cycle.followupsFor(realTarget.folderToken, thread?.id ?? "default").items.length >= 10}
          onClick={() => { if (cycle.enqueueFollowup(realTarget.folderToken, thread?.id ?? "default", value)) setDraft(""); }}>
          {t("Queue follow-up", "В очередь")}
        </button>}
        {running && <button type="button" className="hc-stop" onClick={stop} title={t("Stop local simulation", "Остановить локальную симуляцию")} aria-label={t("Stop", "Остановить")}><Square size={12} fill="currentColor" /><span>{t("Stop", "Остановить")}</span></button>}
        <button type="button" className="hc-send" aria-label={sendLabel} disabled={!value || tooLong || steering || Boolean(realTarget && !canSteer)} onClick={send}>
          <span>{sendLabel}</span><ArrowUp size={16} strokeWidth={2.5} aria-hidden="true" />
        </button>
      </div>
    </div>
  </div>;
}
