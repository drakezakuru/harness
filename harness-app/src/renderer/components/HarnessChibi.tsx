import { useEffect, useId, useRef } from "react";
import { useI18n } from "../i18n";
import HarnessChibiArt from "./HarnessChibiArt";
import "../styles/chibi.css";

const clamp = (value: number, limit: number) => Math.max(-limit, Math.min(limit, value));
const step = 12;
const arrows: Partial<Record<string, readonly [number, number]>> = {
  ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step],
};

export default function HarnessChibi() {
  const { t } = useI18n(), hintId = useId();
  const fieldRef = useRef<HTMLDivElement>(null), buttonRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const field = fieldRef.current!, button = buttonRef.current!;
    const chat = field.closest<HTMLElement>(".hc-chat") ?? field;
    const motion = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    const controls = new AbortController(), options = { signal: controls.signal };
    let x = 0, y = 0, limitX = 0, limitY = 0;
    let frame: number | null = null, timer: number | null = null;
    let drag: { id: number; startX: number; startY: number; x: number; y: number } | null = null;
    let moved = false, pointerX = 0, pointerY = 0;

    function moveTo(nextX: number, nextY: number) {
      x = clamp(nextX, limitX); y = clamp(nextY, limitY);
      button.style.setProperty("--chibi-x", `${x}px`);
      button.style.setProperty("--chibi-y", `${y}px`);
    }
    function measure() {
      const area = field.getBoundingClientRect(), box = button.getBoundingClientRect();
      // Both boxes are centered by the grid. Leave space at the edge for the focus ring.
      limitX = Math.max(0, (area.width - box.width) / 2 - 5);
      limitY = Math.max(0, (area.height - box.height) / 2 - 5);
      moveTo(x, y);
    }
    function look(dx: number, dy: number) {
      const distance = Math.max(72, Math.hypot(dx, dy));
      button.style.setProperty("--chibi-eye-x", `${+(2.8 * dx / distance).toFixed(2)}px`);
      button.style.setProperty("--chibi-eye-y", `${+(2 * dy / distance).toFixed(2)}px`);
    }
    function cancelFrame() {
      if (frame !== null) cancelAnimationFrame(frame);
      frame = null;
    }
    function paint() {
      frame = null;
      if (drag) {
        moveTo(drag.x + pointerX - drag.startX, drag.y + pointerY - drag.startY);
      } else {
        const box = button.getBoundingClientRect();
        look(pointerX - box.left - box.width / 2, pointerY - box.top - box.height / 2);
      }
    }
    function pointerMove(e: PointerEvent) {
      if (drag) {
        if (e.pointerId !== drag.id) return;
        if (Math.hypot(e.clientX - drag.startX, e.clientY - drag.startY) > 3) moved = true;
      } else if (motion?.matches || e.pointerType === "touch") return;
      pointerX = e.clientX; pointerY = e.clientY;
      if (frame === null) frame = requestAnimationFrame(paint);
    }
    function restEyes() {
      if (drag) return;
      cancelFrame(); look(0, 0);
    }
    function grab(e: PointerEvent) {
      if (drag || e.button !== 0 || e.isPrimary === false) return;
      restEyes(); moved = false;
      drag = { id: e.pointerId, startX: e.clientX, startY: e.clientY, x, y };
      button.setPointerCapture(e.pointerId);
      button.dataset.dragging = "true";
    }
    function release() {
      if (!drag) return;
      // Commit the last drag sample even when release arrives before the next paint.
      if (frame !== null) { cancelFrame(); paint(); }
      const { id } = drag; drag = null;
      if (button.hasPointerCapture(id)) button.releasePointerCapture(id);
      delete button.dataset.dragging;
    }
    function endDrag(e: PointerEvent) { if (e.pointerId === drag?.id) release(); }
    function moveByKey(e: KeyboardEvent) {
      if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || drag) return;
      if (e.key === "Home") { e.preventDefault(); moveTo(0, 0); }
      else if (Object.hasOwn(arrows, e.key)) {
        e.preventDefault(); const [dx, dy] = arrows[e.key]!; moveTo(x + dx, y + dy);
      }
    }
    function stopHop() {
      if (timer !== null) window.clearTimeout(timer);
      timer = null; delete button.dataset.hopping;
    }
    // Subscribe to the editor itself. Neither its value nor the input event is needed.
    function hop() {
      if (motion?.matches || timer !== null) return;
      button.dataset.hopping = "true";
      timer = window.setTimeout(stopHop, 320);
    }
    function motionChange() { if (motion?.matches) { restEyes(); stopHop(); } }

    measure();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    if (observer) { observer.observe(field); observer.observe(button); }
    else window.addEventListener("resize", measure, options);
    chat.addEventListener("pointermove", pointerMove, { ...options, passive: true });
    chat.addEventListener("pointerleave", restEyes, options);
    button.addEventListener("pointerdown", grab, options);
    for (const name of ["pointerup", "pointercancel", "lostpointercapture"] as const) button.addEventListener(name, endDrag, options);
    button.addEventListener("keydown", moveByKey, options);
    button.addEventListener("click", e => { if (!moved || e.detail === 0) moveTo(0, 0); }, options);
    window.addEventListener("blur", () => { release(); restEyes(); }, options);
    chat.querySelector(".hc-composer textarea")?.addEventListener("input", hop, options);
    motion?.addEventListener("change", motionChange, options);
    return () => { controls.abort(); observer?.disconnect(); cancelFrame(); release(); stopHop(); };
  }, []);

  const hint = t("Drag or use arrow keys. Tap or press Home to reset.", "Двигайте мышью, пальцем или стрелками. Касание или Home — в центр.");
  return <div className="hc-chibi-stage">
    <div ref={fieldRef} className="hc-chibi-field">
      <button type="button" ref={buttonRef} className="hc-chibi-button" aria-label={t("Sqwidix companion", "Талисман Sqwidix")}
        aria-describedby={hintId} aria-keyshortcuts="ArrowLeft ArrowRight ArrowUp ArrowDown Home">
        <span className="hc-chibi-sprite" aria-hidden="true"><HarnessChibiArt /></span>
      </button>
    </div>
    <span className="hc-chibi-hint" role="tooltip" id={hintId}>{hint}</span>
  </div>;
}
