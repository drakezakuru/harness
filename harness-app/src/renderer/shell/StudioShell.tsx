import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type CSSProperties, type ReactNode } from "react";
import Icon from "../components/icons";
import { useStudio } from "../studio";
import { useI18n } from "../i18n";
import { ModelSetupProvider } from "../settings/modelSetup";
import { BtwProvider } from "../components/BtwPopover";
import WorkspaceApproval from "../components/WorkspaceApproval";
import ConversationPane from "./ConversationPane";
import { EscapeLayerProvider, useEscapeLayer } from "./escapeLayers";
import LeftSidebar from "./LeftSidebar";
const RightTabbedPane = lazy(() => import("./RightTabbedPane"));
const CycleRightPane = lazy(() => import("./CycleRightPane"));
const CommandPalette = lazy(() => import("../components/CommandPalette"));

const SettingsView = lazy(() => import("../settings/SettingsView"));

const compactAt = 900, railWidth = 42, gutters = 24, defaultLeft = 264, defaultRight = 380;
const clamp = (n: number, min: number, max: number) => Math.max(min, Math.min(max, n));
const viewport = () => window.innerWidth;
function watchSize(callback: () => void) {
  window.addEventListener("resize", callback);
  return () => window.removeEventListener("resize", callback);
}

function Divider({ side, value, defaultValue, min, max, percent, change }: {
  side: "left" | "right"; value: number; defaultValue: number; min: number; max: number; percent?: number; change: (n: number) => void;
}) {
  const { t } = useI18n();
  const left = side === "left", sign = left ? 1 : -1;
  const drag = useRef<{ pointer: number; x: number; start: number } | null>(null);
  const valueText = percent !== undefined
    ? t(`${value} px (${percent}%)`, `${value} пикс. (${percent}%)`)
    : t(`${value} px`, `${value} пикс.`);
  return <div className="st-divider" role="separator" aria-orientation="vertical" aria-controls={left ? "studio-navigation" : "studio-inspector"}
    aria-label={left ? t("Navigation width", "Ширина навигации") : t("Inspector width", "Ширина инспектора")} tabIndex={0} aria-valuemin={min} aria-valuemax={max} aria-valuenow={value} aria-valuetext={valueText}
    onKeyDown={e => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const key = e.key.toLowerCase();
      if (!["home", "end", "arrowleft", "arrowright", "enter"].includes(key)) return;
      e.preventDefault();
      if (key === "enter") { change(clamp(defaultValue, min, max)); return; }
      change(clamp(key === "home" ? min : key === "end" ? max : value + sign * (key === "arrowleft" ? -1 : 1) * (e.shiftKey ? 32 : 8), min, max));
    }}
    onPointerDown={e => {
      if (e.button !== 0 || e.isPrimary === false) return;
      e.preventDefault(); e.currentTarget.focus();
      e.currentTarget.setPointerCapture(e.pointerId);
      drag.current = { pointer: e.pointerId, x: e.clientX, start: value };
    }}
    onPointerMove={e => {
      const d = drag.current;
      if (d && e.pointerId === d.pointer) change(clamp(Math.round(d.start + sign * (e.clientX - d.x)), min, max));
    }}
    onPointerUp={e => { if (drag.current?.pointer === e.pointerId) { drag.current = null; e.currentTarget.releasePointerCapture(e.pointerId); } }}
    onLostPointerCapture={() => { drag.current = null; }} onPointerCancel={() => { drag.current = null; }}
  />;
}

/** A narrow pane occupies the foreground. The hidden work area is inert, not merely painted over. */
function PaneFrame({ id, overlay, label, className, children, inactive = false }: { id: string; overlay: boolean; label: string; className: string; children: ReactNode; inactive?: boolean }) {
  const frame = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (!overlay || inactive) return;
    const host = frame.current!;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const shell = host.closest(".studio-shell");
    const preferred = () => host.querySelector<HTMLElement>('[aria-selected="true"]') ?? host.querySelector<HTMLElement>('button:not(:disabled)');
    (preferred() ?? host).focus({ preventScroll: true });
    // The modal takes focus immediately, even if its lazy contents are still loading.
    // Promote focus to the selected tab once it appears, but do not steal focus if
    // the user has already moved it somewhere else.
    const observer = new MutationObserver(() => {
      const target = preferred();
      if (!target) return;
      observer.disconnect();
      if (document.activeElement === host) target.focus({ preventScroll: true });
    });
    if (document.activeElement === host) observer.observe(host, { childList: true, subtree: true });
    // Wait for the commit to remove inert before restoring the former launcher.
    return () => {
      observer.disconnect();
      queueMicrotask(() => {
        if (document.activeElement !== document.body || !shell?.isConnected) return;
        const canRestore = opener && opener !== document.body && opener.isConnected && !opener.closest('[inert], [hidden], :disabled') && opener.getClientRects().length;
        const fallback = shell.querySelector<HTMLElement>('.st-rail:not([inert]) button, .st-nav-frame:not([inert]) button:not(:disabled)');
        (canRestore ? opener : fallback)?.focus({ preventScroll: true });
      });
    };
  }, [overlay, inactive]);
  return <div id={id} ref={frame} className={className} data-overlay={overlay || undefined} tabIndex={overlay ? -1 : undefined}
    role={overlay ? "dialog" : undefined} aria-modal={overlay || undefined} aria-label={overlay ? label : undefined} inert={inactive} onKeyDown={e => {
      if (!overlay || e.key.toLowerCase() !== "tab") return;
      const targets = [...e.currentTarget.querySelectorAll<HTMLElement>('button, a[href], input, select, textarea, [tabindex]')]
        .filter(el => el.tabIndex >= 0 && !el.matches(":disabled") && !el.closest("[hidden], [inert]") && el.getClientRects().length > 0);
      const first = targets[0], last = targets.at(-1);
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last?.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first?.focus(); }
    }}>{children}</div>;
}

/**
 * Integration contract with Z5 (0.1.4.6): the shell owns the layout and renders the preset UI in
 * three places. Z4 declares and renders these slots; the integrator wires them to `renderer/presets/*`
 * after the zone merges — the shell never imports the preset components itself.
 */
export interface StudioShellProps {
  /** Cards on the empty screen («continue with this context»). */
  presetCards?: ReactNode;
  /** Sidebar group «Пресеты». */
  presetsGroup?: ReactNode;
  /** The «Сохранить как пресет» action of the task `···` menu. Absent → the item is not offered. */
  onSavePreset?: () => void;
}

function StudioShellInner({ presetCards, presetsGroup, onSavePreset }: StudioShellProps) {
  const s = useStudio(), { t } = useI18n();
  const width = useSyncExternalStore(watchSize, viewport, () => 1280);
  const [left, setLeft] = useState(defaultLeft), [right, setRight] = useState(defaultRight);
  const [drawer, setDrawer] = useState(false);
  const compact = width < compactAt;
  const approvalIdentity = s.approval?.id ?? s.approval;
  const previousApproval = useRef<typeof approvalIdentity>(null);
  const revealApproval = approvalIdentity !== null && approvalIdentity !== previousApproval.current;
  const showNav = compact ? drawer && !revealApproval : s.sidebar;
  const splitArea = Math.max(0, width - (showNav ? left : railWidth) - gutters);
  const rightMin = Math.max(320, Math.round(splitArea * 0.30));
  const rightMax = Math.min(Math.floor(splitArea * 0.65), splitArea - 360);
  const requiresOverlay = !!s.tab && (compact || rightMax < rightMin);
  const showInspector = !!s.tab && !(revealApproval && requiresOverlay);
  const inspectorOverlay = showInspector && requiresOverlay;
  const hasOverlay = (compact && showNav) || inspectorOverlay;
  const effectiveRight = inspectorOverlay ? Math.min(right, width - 12) : clamp(right, rightMin, rightMax);
  const splitPct = splitArea > 0 ? Math.round((effectiveRight / splitArea) * 100) : 0;
  const closeDrawer = useCallback(() => setDrawer(false), []);
  useEscapeLayer("notice", Boolean(s.notice), s.clearNotice);
  useEscapeLayer("inspector", Boolean(s.tab), s.hidePane);
  useEscapeLayer("drawer", drawer, closeDrawer);
  useEffect(() => { if (!compact || approvalIdentity !== null) closeDrawer(); }, [compact, approvalIdentity, closeDrawer]);
  useLayoutEffect(() => {
    const isNew = approvalIdentity !== null && approvalIdentity !== previousApproval.current;
    previousApproval.current = approvalIdentity;
    // Only the shell knows whether the inspector is covering the new inline card.
    // Leave subsequent explicit Inspect Diff requests alone.
    if (isNew && requiresOverlay) s.hidePane();
  }, [approvalIdentity, s.hidePane, requiresOverlay]);
  const toggleNav = useCallback(() => {
    if (!compact) { s.toggleSidebar(); return; }
    if (!drawer && inspectorOverlay) s.hidePane();
    setDrawer(v => !v);
  }, [compact, drawer, inspectorOverlay, s.toggleSidebar, s.hidePane]);
  useEffect(() => {
    function shortcut(e: KeyboardEvent) {
      if (e.isComposing || e.keyCode === 229 || e.defaultPrevented || e.repeat) return;
      // A cold lazy chunk has not mounted its own Escape handler yet.
      if (s.palette) {
        if (e.key === "Escape" && !document.querySelector("dialog[data-escape-owner='command-palette'][open]")) {
          e.preventDefault();
          s.setPalette(false);
        }
        return;
      }
      if (s.settings !== null) return;
      const key = e.key.toLowerCase();
      if (e.altKey && !e.shiftKey && !e.getModifierState("AltGraph") && (e.ctrlKey !== e.metaKey) && (e.code === "KeyB" || key === "b")) {
        e.preventDefault(); closeDrawer(); s.togglePane(); return;
      }
      if (e.altKey || e.shiftKey) return;
      if ((e.ctrlKey || e.metaKey) && !(e.ctrlKey && e.metaKey)) {
        if (e.code === "Comma" || e.key === ",") {
          e.preventDefault();
          closeDrawer();
          s.openSettings("general");
          return;
        }
        // On a Cyrillic keyboard Ctrl+K can report «л». Keep the advertised
        // physical shortcuts usable without intercepting plain text or AltGr.
        const shortcutKey = /^[а-яё]$/.test(key) && /^Key[KNBJ]$/.test(e.code) ? e.code.slice(3).toLowerCase() : key;
        switch (shortcutKey) {
          case "k": e.preventDefault(); s.setPalette(true); break;
          case "n": e.preventDefault(); closeDrawer(); s.newThread(); break;
          case "b": e.preventDefault(); toggleNav(); break;
          case "j": e.preventDefault(); closeDrawer(); s.togglePane(); break;
        }
      }
    }
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [s.palette, s.settings, s.openSettings, s.setPalette, s.newThread, s.togglePane, closeDrawer, toggleNav]);
  const vars = { "--st-left": `${left}px`, "--st-right": `${effectiveRight}px`, "--st-rail": `${railWidth}px`, "--st-split": `${splitPct}%` } as CSSProperties;
  return <ModelSetupProvider><div className="studio-shell" data-compact={compact || undefined} style={vars}>
    {(!showNav || compact) && <div className="st-rail" inert={hasOverlay}>
      <button type="button" className="sq-icon-btn" aria-label={t("Open navigation", "Открыть навигацию")} aria-expanded={showNav} title={t("Open navigation (Ctrl+B)", "Открыть навигацию (Ctrl+B)")} onClick={toggleNav}><Icon name="sidebar" /></button>
      {compact && <span className="st-rail-label">Sqwidix</span>}
      <button type="button" className="sq-icon-btn" aria-label={t("Search commands", "Поиск команд")} title={t("Command Palette (Ctrl+K)", "Палитра команд (Ctrl+K)")} onClick={() => s.setPalette(true)}><Icon name="cmd" /></button>
      <button type="button" className="sq-icon-btn st-rail-settings" aria-label={t("Settings", "Настройки")} title={t("Settings", "Настройки")} onClick={() => s.openSettings()}><Icon name="gear" /></button>
    </div>}
    {hasOverlay && <div className="st-scrim" aria-hidden="true" onClick={() => drawer ? closeDrawer() : s.hidePane()} />}
    {showNav && <PaneFrame id="studio-navigation" label={t("Navigation", "Навигация")} className="st-nav-frame" overlay={compact} inactive={inspectorOverlay && !drawer}>
      <LeftSidebar onToggle={toggleNav} onNavigate={closeDrawer} presetsGroup={presetsGroup} />
    </PaneFrame>}
    {showNav && !compact && !inspectorOverlay && <Divider side="left" value={left} defaultValue={defaultLeft} min={220} max={360} change={setLeft} />}
    <main className="st-canvas" inert={hasOverlay}><ConversationPane permission={<WorkspaceApproval />} presetCards={presetCards} onSavePreset={onSavePreset} /></main>
    {showInspector && <>
      {!inspectorOverlay && <Divider side="right" value={effectiveRight} defaultValue={defaultRight} min={rightMin} max={rightMax} percent={splitPct} change={setRight} />}
      <PaneFrame id="studio-inspector" label={t("Inspector", "Инспектор")} className="st-inspector-frame" overlay={inspectorOverlay} inactive={compact && drawer}>
        <Suspense fallback={null}>{s.tab?.startsWith("cycle-") ? <CycleRightPane /> : <RightTabbedPane />}</Suspense>
      </PaneFrame>
    </>}
    {s.notice && <div className="st-notice"><span role="status">{s.notice}</span><button className="sq-icon-btn" aria-label={t("Dismiss notification", "Закрыть уведомление")} onClick={s.clearNotice}><Icon name="x" /></button></div>}
    {s.palette && <Suspense fallback={null}><CommandPalette onNavigate={revealCanvas => {
      closeDrawer();
      if (revealCanvas && inspectorOverlay) s.hidePane();
    }} /></Suspense>}
    {s.settings !== null && <Suspense fallback={<p role="status">{t("Loading settings…", "Загрузка настроек…")}</p>}><SettingsView /></Suspense>}
  </div></ModelSetupProvider>;
}

export default function StudioShell(props: StudioShellProps) {
  const s = useStudio();
  return <EscapeLayerProvider suspended={s.palette || s.settings !== null}><BtwProvider><StudioShellInner {...props} /></BtwProvider></EscapeLayerProvider>;
}
