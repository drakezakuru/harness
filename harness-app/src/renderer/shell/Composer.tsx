import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { useStudio } from "../studio";
import { localModelLabel, useI18n, useMessage } from "../i18n";
import { parseBtwCommand, useOptionalBtw } from "../components/BtwPopover";
import Icon from "../components/icons";
import TranscriptExport from "../components/transcriptExport";
import { filterCheckPresets, matchCheckPresetCommand, resolvePresetMode } from "../cycle/presets";
import { parseCycleTrigger, previewFolderToken, useOptionalCycle, type FollowupHandoffTarget } from "../cycle/store";
import type { CycleBudget } from "../cycle/types";
import { MAX_LAUNCH_TEXT_BYTES } from "../../shared/cycle-launch";
import { useQualityShift } from "../quality/useQualityShift";
import { chatCount } from "./chatCounts";
import { AccessModeChip, DeadlineChip, ProjectPicker } from "./ComposerChips";
import { AtFileMenu, SlashMenu } from "./ComposerMenus";
import { ComposerModelPopover, type ReasoningEffort } from "./ComposerModelPopover";
import { WORK_PROFILE_OPTIONS, shouldSendOnKeyDown, type SendShortcutMode, type WorkProfileId } from "./workProfiles";
import { useEscapeLayer } from "./escapeLayers";
import FullAccessModal from "./FullAccessModal";
import type { MenuEntry } from "./MenuPopover";
import {
  DEADLINE_PRESETS,
  launchForMode,
  modeFromPermission,
  needsFullAccessConfirm,
  nextMode,
  permissionFromMode,
  type AccessMode,
  type DeadlineUnit,
} from "./feedModel";
import { readStoredBudget, readStoredMode, writeStoredBudget, writeStoredMode } from "./launchPrefs";

type OpenPopover = "plus" | "mode" | "deadline" | "model" | "project" | "slash" | "at" | null;

const SLASH_BUILTINS = [
  { slug: "cycle", en: "Start a cycle with explicit goal", ru: "Запустить цикл с явной целью" },
  { slug: "btw", en: "Ask a side question without steering", ru: "Побочный вопрос без прерывания цикла" },
] as const;

type HandoffRefusal = "composer-limit" | "queue-limit";
type BlockedReason = "folder" | "checking" | "unavailable";

function matchesHandoffTarget(a: FollowupHandoffTarget, b: FollowupHandoffTarget): boolean {
  return a.folderId === b.folderId && a.folderToken === b.folderToken && a.threadId === b.threadId;
}

function queueGoalWithinLimit(goal: unknown): goal is string {
  return typeof goal === "string" && goal.trim().length > 0 && !goal.includes("\0") &&
    new TextEncoder().encode(goal).length <= MAX_LAUNCH_TEXT_BYTES;
}

export default function Composer({ narrow = false }: { narrow?: boolean }) {
  const {
    thread, draft, setDraft, submit, stop, model, models, setModel,
    permissionMode, setPermissionMode, folderId, folderName, folders, selectFolder, chooseFolder,
    openExample, openSettings, native, diffs, backends,
  } = useStudio();
  const { language, t } = useI18n();
  const message = useMessage();
  const quality = useQualityShift();
  const cycle = useOptionalCycle();
  const btw = useOptionalBtw();

  // W046-06: access mode (`plan` / `careful` / `smart` / `ultra`) and A20 deadline budget.
  const [accessMode, setAccessModeState] = useState<AccessMode>(() => readStoredMode() ?? modeFromPermission(permissionMode));
  const [budget, setBudgetState] = useState<CycleBudget>(() => readStoredBudget());
  const [workProfile, setWorkProfileState] = useState<WorkProfileId>(() => {
    try {
      const saved = localStorage.getItem("sqwidix.workProfile") as WorkProfileId | null;
      return saved && WORK_PROFILE_OPTIONS.some((o) => o.id === saved) ? saved : "persistent";
    } catch { return "persistent"; }
  });
  const [sendShortcut, setSendShortcutState] = useState<SendShortcutMode>(() => {
    try {
      return localStorage.getItem("sqwidix.sendShortcut") === "mod_enter" ? "mod_enter" : "enter";
    } catch { return "enter"; }
  });
  const [favModels, setFavModels] = useState<string[]>(() => {
    try {
      const raw = localStorage.getItem("sqwidix.favModels");
      return raw ? JSON.parse(raw) as string[] : [];
    } catch { return []; }
  });
  const [recentModels, setRecentModels] = useState<string[]>(() => {
    try {
      const raw = localStorage.getItem("sqwidix.recentModels");
      return raw ? JSON.parse(raw) as string[] : [];
    } catch { return []; }
  });
  const [reasoningEffort, setReasoningEffort] = useState<ReasoningEffort>("medium");
  const setWorkProfile = useCallback((next: WorkProfileId) => {
    setWorkProfileState(next);
    try { localStorage.setItem("sqwidix.workProfile", next); } catch { /* ignore */ }
  }, []);
  const toggleSendShortcut = useCallback(() => {
    setSendShortcutState((prev) => {
      const next: SendShortcutMode = prev === "enter" ? "mod_enter" : "enter";
      try { localStorage.setItem("sqwidix.sendShortcut", next); } catch { /* ignore */ }
      return next;
    });
  }, []);
  const toggleFavModel = useCallback((name: string) => {
    setFavModels((prev) => {
      const next = prev.includes(name) ? prev.filter((m) => m !== name) : [...prev, name];
      try { localStorage.setItem("sqwidix.favModels", JSON.stringify(next)); } catch { /* ignore */ }
      return next;
    });
  }, []);
  const recordRecentModel = useCallback((name: string) => {
    setRecentModels((prev) => {
      const next = [name, ...prev.filter((m) => m !== name)].slice(0, 5);
      try { localStorage.setItem("sqwidix.recentModels", JSON.stringify(next)); } catch { /* ignore */ }
      return next;
    });
  }, []);
  const [fullAccessOpen, setFullAccessOpen] = useState(false);
  const fullAccessReturnFocus = useRef<HTMLElement | null>(null);
  const [openPopover, setOpenPopover] = useState<OpenPopover>(null);
  const [slashIndex, setSlashIndex] = useState(0);
  const [modelQuery, setModelQuery] = useState("");
  const [selectedProfileId, setSelectedProfileId] = useState<string>(() => backends?.activeBackendId ?? "local");
  const [customAmount, setCustomAmount] = useState("");
  const [customUnit, setCustomUnit] = useState<DeadlineUnit>("minutes");
  const [customOpen, setCustomOpen] = useState(false);
  // Why the last Enter did not launch; cleared on a draft edit and re-derived from live state below.
  const [blocked, setBlocked] = useState<BlockedReason | null>(null);
  const [handoffRefusal, setHandoffRefusal] = useState<HandoffRefusal | null>(null);

  const input = useRef<HTMLTextAreaElement>(null);
  const barRef = useRef<HTMLDivElement>(null);
  const plusMenu = useRef<HTMLDetailsElement>(null);
  const attachInput = useRef<HTMLInputElement>(null);
  const modelAnchor = useRef<HTMLDivElement>(null);
  const modelChip = useRef<HTMLButtonElement>(null);
  const [steering, setSteering] = useState(false);
  const steeringRef = useRef(false);

  const setAccessMode = useCallback((next: AccessMode) => {
    setAccessModeState(next);
    writeStoredMode(next);
    setPermissionMode?.(permissionFromMode(next));
  }, [setPermissionMode]);

  const requestAccessMode = useCallback((next: AccessMode) => {
    if (next === accessMode) { setOpenPopover(null); return; }
    if (needsFullAccessConfirm(accessMode, next)) {
      // The menu entry is unmounted with the popover, so remember the invoking mode chip for focus restore.
      const active = document.activeElement;
      const anchor = active instanceof HTMLElement ? active.closest(".hc-popover-anchor") : null;
      fullAccessReturnFocus.current = anchor?.querySelector<HTMLElement>(".hc-chip-mode")
        ?? (active instanceof HTMLElement && active !== document.body ? active : null);
      setOpenPopover(null);
      setFullAccessOpen(true);
      return;
    }
    setAccessMode(next);
    setOpenPopover(null);
  }, [accessMode, setAccessMode]);

  const setBudget = useCallback((next: CycleBudget) => {
    setBudgetState(next);
    writeStoredBudget(next);
  }, []);

  // W046-06: Ctrl+Shift+M cycles the access mode; switching into `ultra` still asks confirmation.
  useEffect(() => {
    function onShortcut(e: globalThis.KeyboardEvent) {
      if (e.isComposing || e.repeat || e.defaultPrevented) return;
      if (!(e.ctrlKey || e.metaKey) || !e.shiftKey || e.altKey) return;
      // `code` is layout-independent: a Cyrillic keyboard reports «М» for the same physical key.
      if (e.code !== "KeyM") return;
      e.preventDefault();
      if (cycle?.midCycleLocked) return;
      requestAccessMode(nextMode(accessMode));
    }
    window.addEventListener("keydown", onShortcut);
    return () => window.removeEventListener("keydown", onShortcut);
  }, [accessMode, cycle?.midCycleLocked, requestAccessMode]);

  const closePopover = useCallback(() => {
    setOpenPopover(null);
    setCustomOpen(false);
    setModelQuery("");
  }, []);
  // Pick/Escape/toggle/Manage return focus to the model chip; outside clicks only close (see below).
  const closeModelPopover = useCallback(() => {
    closePopover();
    modelChip.current?.focus({ preventScroll: true });
  }, [closePopover]);
  const dismissComposerPopover = useCallback(() => {
    if (openPopover === "model") closeModelPopover();
    else closePopover();
  }, [closeModelPopover, closePopover, openPopover]);
  useEscapeLayer("composer-menu", openPopover !== null && openPopover !== "plus" && openPopover !== "slash" && openPopover !== "at", dismissComposerPopover);
  // Outside pointerdown/mousedown closes the model popover without touching the draft or moving
  // focus off the clicked target; `openPopover` stays the single source of truth for composer popovers.
  useEffect(() => {
    if (openPopover !== "model") return;
    const onPointerDown = (e: Event) => {
      if (e.target instanceof Node && modelAnchor.current?.contains(e.target)) return;
      closePopover();
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("mousedown", onPointerDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("mousedown", onPointerDown);
    };
  }, [openPopover, closePopover]);

  const running = !!thread?.running;
  const realTarget = cycle?.engineMode === "real" && cycle.midCycleLocked && folderId && cycle.activeCycle?.folderId === folderId ? cycle.activeCycle : null;
  const fakeRunning = cycle?.engineMode === "fake" && cycle.midCycleLocked && cycle.activeCycle ? cycle.activeCycle : null;
  const isActiveRun = Boolean(realTarget || fakeRunning || running);
  const canSteer = Boolean(realTarget && !["starting", "recovering", "stopping"].includes(realTarget.state));

  const draftContext = `${folderId ?? ""}/${thread?.id ?? ""}`;
  const latestDraft = useRef({ text: draft, context: draftContext });
  latestDraft.current = { text: draft, context: draftContext };
  const validation = useId(), value = draft.trim(), tooLong = value.length > 20_000;

  // Two-phase queue → composer handoff: mount an exact endpoint, then claim/receipt into the draft.
  // Target matches CyclePanel.tsx:58 for both the preview token and the active run token.
  const hasCycle = Boolean(cycle);
  const cycleMode = cycle?.engineMode;
  const activeCycleToken = cycle?.activeCycle?.folderToken;
  const handoffFolderToken = hasCycle
    ? activeCycleToken ?? (cycleMode === "fake" ? previewFolderToken(folderId ?? "local-preview") : folderId)
    : null;
  const handoffThreadId = thread?.id ?? "default";
  const handoffTarget = useMemo<FollowupHandoffTarget | null>(
    () => (hasCycle && handoffFolderToken
      ? { folderId: folderId ?? null, folderToken: handoffFolderToken, threadId: handoffThreadId }
      : null),
    [hasCycle, handoffFolderToken, folderId, handoffThreadId],
  );
  const registerComposerEndpoint = cycle?.registerComposerEndpoint;
  const completeFollowupHandoff = cycle?.completeFollowupHandoff;
  const releaseFollowupHandoff = cycle?.releaseFollowupHandoff;
  const followupHandoff = cycle?.followupHandoff ?? null;
  const processedHandoffRef = useRef<string | null>(null);

  useEffect(() => {
    if (!registerComposerEndpoint || !handoffTarget) return;
    return registerComposerEndpoint(handoffTarget);
  }, [registerComposerEndpoint, handoffTarget]);

  useEffect(() => {
    setHandoffRefusal(null);
  }, [handoffTarget?.folderId, handoffTarget?.folderToken, handoffTarget?.threadId]);

  // The refusal notice belongs to one Enter attempt: any draft edit supersedes it.
  useEffect(() => {
    setBlocked(null);
  }, [draft]);
  // Keep the notice in sync with the store: drop it once the blocking condition resolves or folder
  // availability changes, but keep an accurate "engine unavailable" error while it is still true.
  useEffect(() => {
    setBlocked((prev) => {
      if (prev === null) return prev;
      if (!cycle || cycle.engineMode !== "real") return null;
      if (prev === "folder") return folderId ? null : prev;
      if (prev === "checking") {
        if (cycle.statusLoading) return prev;
        return cycle.statusUnavailable ? "unavailable" : null;
      }
      if (cycle.statusUnavailable) return prev;
      return cycle.statusLoading ? "checking" : null;
    });
  }, [folderId, cycle?.engineMode, cycle?.statusLoading, cycle?.statusUnavailable]);

  useEffect(() => {
    if (!followupHandoff || !handoffTarget || !completeFollowupHandoff || !releaseFollowupHandoff) return;
    if (!matchesHandoffTarget(followupHandoff.target, handoffTarget)) return;
    if (processedHandoffRef.current === followupHandoff.claimId) return;
    processedHandoffRef.current = followupHandoff.claimId;
    const goal = followupHandoff.item.goal;
    if (!queueGoalWithinLimit(goal)) {
      setHandoffRefusal("queue-limit");
      releaseFollowupHandoff(followupHandoff.claimId, handoffTarget);
      return;
    }
    const existingDraft = latestDraft.current.text;
    const mergedDraft = existingDraft === "" ? goal : `${existingDraft}\n\n${goal}`;
    if (mergedDraft.trim().length > 20_000) {
      setHandoffRefusal("composer-limit");
      releaseFollowupHandoff(followupHandoff.claimId, handoffTarget);
      return;
    }
    const receipt = completeFollowupHandoff(followupHandoff.claimId, handoffTarget);
    if (!receipt) return;
    if (receipt.claimId !== followupHandoff.claimId ||
        receipt.item.id !== followupHandoff.item.id ||
        receipt.item.goal !== followupHandoff.item.goal ||
        receipt.item.createdAt !== followupHandoff.item.createdAt ||
        !matchesHandoffTarget(receipt.target, handoffTarget)) {
      return;
    }
    setDraft(mergedDraft);
    input.current?.focus();
    setHandoffRefusal(null);
  }, [followupHandoff, handoffTarget, completeFollowupHandoff, releaseFollowupHandoff, setDraft]);

  useLayoutEffect(() => {
    const el = input.current; if (!el) return;
    const fit = () => { el.style.height = "auto"; el.style.height = `${el.scrollHeight}px`; };
    fit();
    if (typeof ResizeObserver === "undefined") return;
    let width = el.clientWidth;
    const observer = new ResizeObserver(() => { if (width !== el.clientWidth) { width = el.clientWidth; fit(); } });
    observer.observe(el); return () => observer.disconnect();
  }, [draft]);

  // Slash (`/`) check presets & commands menu (W046-05).
  const slashQuery = useMemo(() => {
    if (!draft.startsWith("/") || draft.includes("\n") || draft.includes(" ")) return null;
    return draft.slice(1);
  }, [draft]);

  const slashEntries = useMemo<MenuEntry<string>[]>(() => {
    if (slashQuery === null) return [];
    const q = slashQuery.toLocaleLowerCase();
    const presets = filterCheckPresets(slashQuery, language).map<MenuEntry<string>>((p) => ({
      id: `preset:${p.id}`,
      label: `/${p.slug}`,
      tail: language === "ru" ? p.labelRu : p.labelEn,
      description: language === "ru" ? p.descriptionRu : p.descriptionEn,
      icon: <Icon name="list" />,
    }));
    const builtins = SLASH_BUILTINS.filter((c) => !q || c.slug.includes(q) || c.ru.toLowerCase().includes(q) || c.en.toLowerCase().includes(q)).map<MenuEntry<string>>((c) => ({
      id: `cmd:${c.slug}`,
      label: `/${c.slug}`,
      description: language === "ru" ? c.ru : c.en,
      icon: <Icon name="cmd" />,
    }));
    return [...presets, ...builtins];
  }, [slashQuery, language]);

  useEffect(() => { setSlashIndex(0); }, [slashQuery]);
  const slashVisible = openPopover === "slash" || (openPopover === null && slashQuery !== null && slashEntries.length > 0);

  // Context (`@`) file picker from current diffs / active cycle file changes.
  const atQuery = useMemo(() => {
    const m = /(?:^|\s)@([^\s@]*)$/.exec(draft);
    return m ? m[1]!.toLocaleLowerCase() : null;
  }, [draft]);
  const atFiles = useMemo(() => {
    if (atQuery === null) return [];
    const fromDiffs = diffs.map((d) => d.path);
    const fromCycle = (cycle?.activeCycle?.fileChanges ?? []).map((f) => f.path);
    const all = [...new Set([...fromDiffs, ...fromCycle])];
    return (atQuery ? all.filter((p) => p.toLocaleLowerCase().includes(atQuery)) : all).slice(0, 8);
  }, [atQuery, diffs, cycle?.activeCycle?.fileChanges]);
  const atVisible = openPopover === "at" && atQuery !== null && atFiles.length > 0;

  function applySlashPick(entryId: string) {
    if (entryId.startsWith("preset:")) {
      const slug = entryId.slice("preset:".length);
      setDraft(`/${slug} `);
      setOpenPopover(null);
      input.current?.focus();
      return;
    }
    if (entryId.startsWith("cmd:")) {
      const slug = entryId.slice("cmd:".length);
      setDraft(`/${slug} `);
      setOpenPopover(null);
      input.current?.focus();
    }
  }

  function applyAtPick(path: string) {
    const next = draft.replace(/(^|\s)@[^\s@]*$/, `$1@${path} `);
    setDraft(next);
    setOpenPopover(null);
    input.current?.focus();
  }

  // «Прикрепить файл…»: the picker is local; chosen files become @mentions in the draft.
  function attachFiles(files: FileList | null) {
    const names = Array.from(files ?? []).map((f) => f.name).filter(Boolean);
    if (names.length) setDraft(`${draft.replace(/\s+$/, "")}${draft.trim() ? " " : ""}${names.map((n) => `@${n}`).join(" ")}`);
    input.current?.focus();
  }

  function launchFromComposer(textOverride?: string) {
    const raw = (textOverride ?? draft).trim();
    if (!raw || raw.length > 20_000 || steeringRef.current) return;
    const btwQuestion = parseBtwCommand(raw);
    if (btwQuestion !== null && btw) {
      setDraft("");
      setOpenPopover(null);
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

    // W046-06: while a cycle runs in this folder (real or simulated), Enter queues the follow-up message.
    const activeRun = realTarget ?? fakeRunning;
    if (activeRun && cycle) {
      if (cycle.enqueueFollowup(activeRun.folderToken, thread?.id ?? "default", raw)) {
        setDraft("");
        setOpenPopover(null);
      }
      input.current?.focus();
      return;
    }

    if (quality.requestCommand(raw)) {
      setDraft("");
      setOpenPopover(null);
      return;
    }

    // W046-05: Enter (or ↑) starts the cycle immediately — the message is the goal. This also holds
    // while a local note thread is running: a thread is not a cycle, so it never swallows the goal.
    if (cycle) {
      if (realUnavailable) {
        // Never a silent no-op: remember why (rendered from live state so it never goes stale).
        setBlocked(!folderId ? "folder" : cycle.statusLoading ? "checking" : "unavailable");
        setOpenPopover(null); input.current?.focus(); return;
      }
      const presetCmd = matchCheckPresetCommand(raw);
      const explicitGoal = parseCycleTrigger(raw);
      const goalText = explicitGoal !== null ? explicitGoal : (presetCmd?.goal ?? raw);
      if (!goalText) {
        // Bare `/bugfix` without goal text: keep the prefix in the input so the user types their goal.
        setOpenPopover(null);
        input.current?.focus();
        return;
      }
      const resolved = presetCmd ? resolvePresetMode(presetCmd.preset.id, accessMode) : null;
      const effectiveMode = resolved ? resolved.mode : accessMode;
      const baseLaunch = launchForMode(effectiveMode);
      const phase = resolved ? resolved.phase : baseLaunch.phase;
      const approval = resolved && resolved.phase === "plan" && effectiveMode !== "ultra" ? baseLaunch.approval : baseLaunch.approval;
      const launchModel = model && model !== "Local review" && model !== "Local notes" ? model : undefined;
      const sentDraft = draft;
      steeringRef.current = true;
      setSteering(true);
      void cycle.startCycle({
        launch: {
          text: goalText,
          approval,
          phase,
          budget,
          ...(launchModel ? { model: launchModel } : {}),
          project: folderId,
        },
        folderName,
      }).then((ok) => {
        if (ok && latestDraft.current.text === sentDraft && latestDraft.current.context === draftContext) {
          setDraft("");
        }
      }).finally(() => {
        steeringRef.current = false;
        setSteering(false);
      });
      setOpenPopover(null);
      input.current?.focus();
      return;
    }

    submit(raw, "composer");
    setOpenPopover(null);
    input.current?.focus();
  }

  function steerNow() {
    if (!realTarget || !cycle || !canSteer || !value || tooLong || steeringRef.current) return;
    steeringRef.current = true;
    setSteering(true);
    const sentDraft = draft;
    void cycle.steerCycle(realTarget.cycle, value).then(ok => {
      if (ok && latestDraft.current.text === sentDraft && latestDraft.current.context === draftContext) setDraft("");
    }).finally(() => { steeringRef.current = false; setSteering(false); });
  }

  function stopActive() {
    if (realTarget && cycle) {
      void cycle.stopCycle(realTarget.cycle, "graceful");
      return;
    }
    if (fakeRunning && cycle) {
      void cycle.stopCycle(fakeRunning.cycle, "graceful");
      return;
    }
    stop();
  }

  function onKey(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
    // Ctrl+Enter sends an immediate steer note while a real cycle is running.
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && realTarget && canSteer) {
      e.preventDefault();
      if (!e.repeat) steerNow();
      return;
    }
    if (slashVisible && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
      if (e.key === "ArrowDown") { e.preventDefault(); setSlashIndex((i) => (i + 1) % slashEntries.length); return; }
      if (e.key === "ArrowUp") { e.preventDefault(); setSlashIndex((i) => (i - 1 + slashEntries.length) % slashEntries.length); return; }
      if ((e.key === "Enter" || e.key === "Tab") && slashEntries[slashIndex]) {
        e.preventDefault();
        if (!e.repeat) applySlashPick(slashEntries[slashIndex]!.id);
        return;
      }
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); setOpenPopover("plus"); closePopover(); return; }
    }
    if (!shouldSendOnKeyDown(e, sendShortcut)) return;
    e.preventDefault();
    if (!e.repeat) launchFromComposer();
  }

  /** Closes the + menu and returns focus to its summary, then runs the action (focus restoration contract). */
  function menuAction(action: () => void) {
    const details = plusMenu.current;
    if (details) details.open = false;
    setOpenPopover((p) => (p === "plus" ? null : p));
    (details?.querySelector("summary") ?? input.current)?.focus();
    action();
  }

  const modeEntries: MenuEntry<AccessMode>[] = useMemo(() => [
    { id: "plan", label: t("Plan only", "Только план"), description: t("Reads and drafts a plan; edits start after your approval", "Читает и пишет план; правки — после вашего одобрения"), icon: <Icon name="bulb" />, checked: accessMode === "plan" },
    { id: "careful", label: t("Ask before changes", "Спрашивать перед правками"), description: t("Every file write and terminal command asks for your approval", "Каждая запись и команда — с вашим разрешением"), icon: <Icon name="shield" />, checked: accessMode === "careful" },
    { id: "smart", label: t("Ask on risk", "Спрашивать при риске"), description: t("Routine edits in the workspace run without asking", "Рутина в рабочей папке — без вопросов"), icon: <Icon name="shieldok" />, risk: "mid", checked: accessMode === "smart" },
    { id: "ultra", label: t("Full access", "Полный доступ"), description: t("Fewer confirmations. The hard floor (outside folder, secrets) stays", "Меньше подтверждений. Жёсткий пол (вне папки, секреты) остаётся"), icon: <Icon name="shield" />, risk: "hi", checked: accessMode === "ultra" },
  ], [accessMode, t]);

  const deadlineEntries: MenuEntry<string>[] = useMemo(() => {
    const presetLabel = (id: string) => {
      switch (id) {
        case "none": return t("No limit", "Без лимита");
        case "30m": return t("30 minutes", "30 минут");
        case "2h": return t("2 hours", "2 часа");
        case "200s": return t("200 steps", "200 шагов");
        default: return id;
      }
    };
    return DEADLINE_PRESETS.map((p) => {
      const same = (p.budget.seconds ?? 0) === (budget.seconds ?? 0) && (p.budget.steps ?? 0) === (budget.steps ?? 0);
      return { id: p.id, label: presetLabel(p.id), checked: same };
    });
  }, [budget, t]);

  // Model popover: two-column «profile → model» over configured backends + studio models.
  const profiles = useMemo(() => {
    const list = backends?.profiles?.length ? backends.profiles : [{ id: "local", label: t("Default profile", "По умолчанию"), url: "", kind: "local" as const }];
    return list;
  }, [backends?.profiles, t]);

  const activeProfile = profiles.find((p) => p.id === selectedProfileId) ?? profiles[0]!;
  const profileModels = useMemo(() => {
    const set = new Set<string>();
    const scoped = backends?.scopes?.[activeProfile.id]?.llm?.model;
    if (scoped) set.add(scoped);
    if (activeProfile.id === (backends?.activeBackendId ?? "local")) {
      for (const m of models) if (m) set.add(m);
    }
    return [...set];
  }, [activeProfile.id, backends?.activeBackendId, backends?.scopes, models]);

  const filteredModels = useMemo(() => {
    const q = modelQuery.trim().toLocaleLowerCase();
    return q ? profileModels.filter((m) => m.toLocaleLowerCase().includes(q)) : profileModels;
  }, [profileModels, modelQuery]);

  const count = thread?.messages.length ?? 0;
  const extra = tooLong ? chatCount(language, value.length - 20_000, "character") : "";
  const modeText = t(
    accessMode === "plan" ? "Plan only" : accessMode === "careful" ? "Ask before changes" : accessMode === "smart" ? "Ask on risk" : "Full access",
    accessMode === "plan" ? "Только план" : accessMode === "careful" ? "Спрашивать перед правками" : accessMode === "smart" ? "Спрашивать при риске" : "Полный доступ",
  );
  const placeholder = isActiveRun
    ? t("Keep typing — message will be queued", "Пишите дальше — сообщение встанет в очередь")
    : thread
      ? t("Ask for follow-up changes…", "Что дальше? Уточните задачу…")
      : t("Describe a task — @ to add a file, / for commands and presets", "Опишите задачу — @ добавить файл, / команды и пресеты");
  const realUnavailable = Boolean(cycle && cycle.engineMode === "real" && (!folderId || cycle.statusLoading || cycle.statusUnavailable));
  const sendDisabled = !value || tooLong || steering || Boolean(cycle?.busy) || realUnavailable;

  return (
    <div className="hc-composer-wrap">
      {slashVisible && (
        <SlashMenu
          entries={slashEntries}
          selectedIndex={slashIndex}
          onHover={setSlashIndex}
          onPick={applySlashPick}
        />
      )}

      {atVisible && (
        <AtFileMenu files={atFiles} onPick={applyAtPick} />
      )}

      <div className={`hc-composer${!thread ? " hc-composer-empty" : ""}${narrow ? " hc-composer-narrow" : ""}`}>
        {!thread && (
          <ProjectPicker
            folders={folders ?? []}
            folderId={folderId}
            folderName={folderName}
            open={openPopover === "project"}
            onToggle={() => setOpenPopover((p) => (p === "project" ? null : "project"))}
            onClose={closePopover}
            onSelectFolder={(id) => { selectFolder(id); setOpenPopover(null); }}
            onChooseFolder={() => void chooseFolder()}
          />
        )}

        <textarea
          ref={input}
          aria-label={t("Message", "Сообщение")}
          aria-invalid={tooLong || undefined}
          aria-describedby={tooLong ? validation : undefined}
          rows={thread ? 1 : 2}
          value={draft}
          onKeyDown={onKey}
          onChange={(e) => {
            const v = e.target.value;
            setDraft(v);
            if (openPopover !== "slash" && v.startsWith("/") && !v.includes(" ") && !v.includes("\n")) {
              setOpenPopover("slash");
            } else if (openPopover === "slash" && (!v.startsWith("/") || v.includes(" "))) {
              setOpenPopover(null);
            } else if (/(?:^|\s)@[^\s@]*$/.test(v)) {
              setOpenPopover("at");
            } else if (openPopover === "at") {
              setOpenPopover(null);
            }
          }}
          placeholder={placeholder}
        />

        {blocked && (
          <p className="hc-validation" role="status">
            {blocked === "folder"
              ? t("Select a project folder to start a cycle.", "Выберите папку проекта, чтобы запустить цикл.")
              : blocked === "checking"
                ? t("Checking the engine — try again in a moment.", "Проверяю движок — попробуйте через мгновение.")
                : t("The engine is unavailable. Check the connection in Settings.", "Движок недоступен. Проверьте подключение в настройках.")}
          </p>
        )}
        {handoffRefusal && (
          <p className="hc-validation" role="alert" data-error-code={handoffRefusal === "composer-limit" ? "followup_composer_limit" : "followup_queue_limit"}>
            {handoffRefusal === "composer-limit"
              ? t("Follow-up not added: the combined draft would exceed 20,000 characters.", "Задача не добавлена: объединённый черновик превысит 20 000 символов.")
              : t("Follow-up not added: the queued goal is over the text limit.", "Задача не добавлена: цель в очереди превышает лимит текста.")}
          </p>
        )}
        {tooLong && (
          <p className="hc-validation" id={validation} role="status">
            {t(`Remove ${extra}. The limit is 20,000 characters.`, `Сократите сообщение на ${extra}. Максимум — 20 000 символов.`)}
          </p>
        )}

        <div className="hc-composer-bar" ref={barRef}>
          <div className="hc-composer-tools">
            {/* + chip (files and context): a native disclosure keeps its tested keyboard and focus behaviour */}
            <details className="hc-plus hc-popover-anchor" ref={plusMenu}
              onToggle={(e) => { if (e.currentTarget.open && openPopover && openPopover !== "plus") closePopover(); setOpenPopover(e.currentTarget.open ? "plus" : null); }}
              onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) { e.currentTarget.open = false; setOpenPopover(null); } }}
              onKeyDown={(e) => { if (e.key === "Escape" && plusMenu.current?.open) { e.preventDefault(); e.stopPropagation(); menuAction(() => {}); } }}>
              <summary className="sq-chip hc-chip-plus" data-testid="composer-plus" aria-label={t("Local actions", "Локальные действия")} title={t("Files and context", "Файлы и контекст")}>
                <Icon name="plus" />
              </summary>
              <div className="sq-popover hc-popover-up hc-menu" role="menu" aria-label={t("Files and context", "Файлы и контекст")}>
                <span className="hc-menu-folder"><Icon name="folder" size={13} />{folderName || t("No folder selected", "Папка не выбрана")}</span>
                <button type="button" onClick={() => menuAction(() => void chooseFolder())}><Icon name="folder" size={15} />{t("Choose folder", "Выбрать папку")}</button>
                <button type="button" onClick={() => menuAction(() => attachInput.current?.click())}><Icon name="file" size={15} />{t("Attach file…", "Прикрепить файл…")}</button>
                <input hidden type="file" multiple ref={attachInput} aria-label={t("Attach local files", "Прикрепить локальные файлы")} onChange={(e) => { attachFiles(e.currentTarget.files); e.currentTarget.value = ""; }} />
                {realTarget && canSteer && <button type="button" disabled={!value || tooLong} onClick={() => menuAction(steerNow)}><Icon name="up" size={15} />{t("Send guidance now (Ctrl+Enter)", "Уточнить сразу (Ctrl+Enter)")}</button>}
                <button type="button" disabled={!value || tooLong || Boolean(realTarget)} title={message("composerNoteTitle")} onClick={() => menuAction(() => { if (value && !tooLong) { submit(value, "composer"); input.current?.focus(); } })}><Icon name="note" size={15} />{message("composerNote")}</button>
                <button type="button" onClick={() => menuAction(openExample)}><Icon name="list" size={15} />{t("Open example thread", "Открыть пример треда")}</button>
                {thread && count > 0 && <TranscriptExport key={thread.id} thread={thread} native={native} menuAction={menuAction} />}
                <button type="button" onClick={() => menuAction(quality.revealReview)}><Icon name="check" size={15} />{t("Local QA review", "Локальная QA-проверка")}</button>
              </div>
            </details>

            <AccessModeChip
              accessMode={accessMode}
              modeText={modeText}
              narrow={narrow}
              open={openPopover === "mode"}
              disabled={Boolean(cycle?.midCycleLocked)}
              entries={modeEntries}
              onToggle={() => setOpenPopover((p) => (p === "mode" ? null : "mode"))}
              onPick={requestAccessMode}
              onClose={closePopover}
            />

            <DeadlineChip
              budget={budget}
              narrow={narrow}
              open={openPopover === "deadline"}
              entries={deadlineEntries}
              customOpen={customOpen}
              customAmount={customAmount}
              customUnit={customUnit}
              onToggle={() => setOpenPopover((p) => (p === "deadline" ? null : "deadline"))}
              onSetBudget={setBudget}
              onClose={closePopover}
              onSetCustomOpen={setCustomOpen}
              onSetCustomAmount={setCustomAmount}
              onSetCustomUnit={setCustomUnit}
            />
          </div>

          <div className="hc-send-group">
            {/* Model chip with «profile → model» popover */}
            <div className="hc-popover-anchor" ref={modelAnchor}>
              <button
                ref={modelChip}
                type="button"
                className="sq-chip hc-chip-model"
                aria-label={t(`Model: ${model ? localModelLabel(model, t) : t("Default profile", "По умолчанию")}`, `Модель: ${model ? localModelLabel(model, t) : t("По умолчанию", "По умолчанию")}`)}
                aria-haspopup="menu"
                aria-expanded={openPopover === "model"}
                title={t(`Model: ${model ? localModelLabel(model, t) : t("Default profile", "По умолчанию")}`, `Модель: ${model ? localModelLabel(model, t) : t("По умолчанию", "По умолчанию")}`)}
                onClick={() => {
                  setSelectedProfileId(backends?.activeBackendId ?? "local");
                  if (openPopover === "model") closeModelPopover();
                  else setOpenPopover("model");
                }}
              >
                <span className="hc-chip-model-name">{model ? localModelLabel(model, t) : t("Default profile", "По умолчанию")}</span>
                <Icon name="chev" size={14} />
              </button>
              {openPopover === "model" && (
                <ComposerModelPopover
                  model={model}
                  profiles={profiles}
                  activeProfileId={activeProfile.id}
                  filteredModels={filteredModels}
                  modelQuery={modelQuery}
                  favorites={favModels}
                  recent={recentModels}
                  reasoningEffort={reasoningEffort}
                  onToggleFavorite={toggleFavModel}
                  onChangeEffort={setReasoningEffort}
                  onSelectProfile={setSelectedProfileId}
                  onQueryChange={setModelQuery}
                  onPickModel={(name) => { recordRecentModel(name); setModel(name); closeModelPopover(); }}
                  onManageModels={() => {
                    // One settings flow: close the popover first (menuAction would keep it open) and
                    // return focus to the chip so Settings restores it when closing.
                    closeModelPopover();
                    openSettings("model");
                  }}
                />
              )}
            </div>

            {/* Work profile switcher (`Flash`/`Cardinal`/`Persistent`/`Crash Test`) & send shortcut */}
            <label className="hc-work-profile-wrap" aria-label={t("Work profile", "Профиль работы")}>
              <select
                className="sq-chip hc-work-profile-select"
                aria-label={t("Work profile", "Профиль работы")}
                value={workProfile}
                onChange={(e) => setWorkProfile(e.currentTarget.value as WorkProfileId)}
              >
                {WORK_PROFILE_OPTIONS.map((opt) => (
                  <option key={opt.id} value={opt.id} title={language === "ru" ? opt.hintRu : opt.hintEn}>
                    {language === "ru" ? opt.labelRu : opt.labelEn}
                  </option>
                ))}
              </select>
            </label>
            <button
              type="button"
              className="sq-chip hc-send-shortcut-toggle"
              aria-pressed={sendShortcut === "mod_enter"}
              aria-label={sendShortcut === "mod_enter" ? t("Send shortcut: Mod+Enter", "Отправка: Mod+Enter") : t("Send shortcut: Enter", "Отправка: Enter")}
              title={t("Toggle Enter vs Ctrl/Cmd+Enter send shortcut", "Переключить Enter / Ctrl+Enter")}
              onClick={toggleSendShortcut}
            >
              {sendShortcut === "mod_enter" ? "Mod+↵" : "↵"}
            </button>

            {/* Round ↑ button that becomes ■ while running (W046-05 / W046-06) */}
            {isActiveRun ? (
              <button
                type="button"
                className="hc-send hc-send-stop"
                onClick={stopActive}
                disabled={Boolean(realTarget && ["starting", "stopping"].includes(realTarget.state))}
                title={t("Stop", "Остановить")}
                aria-label={t("Stop", "Остановить")}
              >
                <Icon name="stop" size={14} />
              </button>
            ) : (
              <button
                type="button"
                className={`hc-send${!value ? " off" : ""}`}
                aria-label={t("Send", "Отправить")}
                title={t("Send (Enter)", "Отправить (Enter)")}
                disabled={sendDisabled}
                onClick={() => launchFromComposer()}
              >
                <Icon name="up" size={16} />
              </button>
            )}
          </div>
        </div>
      </div>

      <FullAccessModal
        open={fullAccessOpen}
        returnFocus={fullAccessReturnFocus.current}
        onConfirm={() => {
          fullAccessReturnFocus.current = null;
          setAccessMode("ultra");
          setFullAccessOpen(false);
        }}
        onCancel={() => {
          fullAccessReturnFocus.current = null;
          setFullAccessOpen(false);
        }}
      />
    </div>
  );
}
