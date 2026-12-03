// @vitest-environment jsdom
import { Profiler } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import HarnessChibi from "../../src/renderer/components/HarnessChibi";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";

afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); localStorage.clear(); });

const offset = (button: HTMLElement, axis: string) => parseFloat(button.style.getPropertyValue(`--chibi-${axis}`)) || 0;
const point = (clientX: number, clientY: number, pointerId = 1, pointerType = "mouse") => ({ clientX, clientY, pointerId, pointerType, isPrimary: true, button: 0 });

function SwitchLanguage() {
  const { setLanguage } = useI18n();
  return <button onClick={() => setLanguage("ru")}>RU</button>;
}

function setup(reduced = false) {
  vi.useFakeTimers();
  const frames = new Map<number, FrameRequestCallback>();
  let sequence = 0;
  vi.stubGlobal("requestAnimationFrame", (fn: FrameRequestCallback) => { frames.set(++sequence, fn); return sequence; });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => frames.delete(id));
  const paint = () => { const batch = [...frames.values()]; frames.clear(); batch.forEach(fn => fn(16)); };
  const media = Object.assign(new EventTarget(), { matches: reduced });
  vi.stubGlobal("matchMedia", () => media);

  // jsdom has neither CSS layout nor native pointer capture. Model just the centered
  // drag field and the button's translated box; the rest of the DOM is real.
  const size = { width: 320, height: 140 };
  const rect = () => new DOMRect(40, 60, size.width, size.height);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.matches(".hc-chibi-stage, .hc-chibi-field")) return rect();
    if (this.matches(".hc-chibi-stage button")) return new DOMRect(40 + (size.width - 80) / 2 + offset(this, "x"), 60 + (size.height - 80) / 2 + offset(this, "y"), 80, 80);
    return new DOMRect();
  });
  let resized = () => {};
  const disconnect = vi.fn();
  vi.stubGlobal("ResizeObserver", class {
    constructor(notify: () => void) { resized = notify; }
    observe() {} disconnect = disconnect;
  });
  const renders = vi.fn();
  const view = render(<LanguageProvider><section className="hc-chat"><div className="hc-greeting">
    <Profiler id="mascot" onRender={renders}><HarnessChibi /></Profiler>
  </div><div className="hc-composer"><textarea aria-label="Message" /></div>
    <input aria-label="Search" /><SwitchLanguage /></section>
    <section className="hc-chat"><div className="hc-composer"><textarea aria-label="Other chat" /></div></section>
  </LanguageProvider>);
  const button = screen.getByRole("button", { name: "Sqwidix companion" });
  button.setPointerCapture = vi.fn(); button.releasePointerCapture = vi.fn(); button.hasPointerCapture = () => true;
  return { button, chat: button.closest(".hc-chat")!, input: screen.getByRole("textbox", { name: "Message" }),
    media, frames, paint, renders, size, resized: () => resized(), rect, disconnect, unmount: view.unmount };
}

it("keeps a localized name, description and keyboard focus through a language change", () => {
  const { button } = setup();
  const hint = document.getElementById(button.getAttribute("aria-describedby")!)!;
  expect(hint.textContent).toMatch(/drag/i);
  expect(hint.textContent).toMatch(/arrow/i);
  expect(hint.textContent).toContain("Home");
  button.focus();
  fireEvent.keyDown(button, { key: "ArrowRight" }); fireEvent.keyDown(button, { key: "ArrowUp" });
  expect(offset(button, "x")).toBeGreaterThan(0); expect(offset(button, "y")).toBeLessThan(0);
  fireEvent.click(screen.getByRole("button", { name: "RU" }));
  expect(screen.getByRole("button", { name: "Талисман Sqwidix" })).toBe(button);
  expect(document.activeElement).toBe(button);
  expect(hint.textContent).toMatch(/стрелк/i); expect(hint.textContent).toContain("Home");
  fireEvent.keyDown(button, { key: "Home" });
  expect([offset(button, "x"), offset(button, "y")]).toEqual([0, 0]);
});

it("coalesces gaze updates into one frame without React commits or an idle loop", () => {
  const { button, chat, frames, paint, renders } = setup();
  const commits = renders.mock.calls.length;
  expect(button.querySelector("[data-chibi-eyes]")).toBeTruthy();
  expect(frames.size).toBe(0);
  fireEvent.pointerMove(chat, point(300, 240)); fireEvent.pointerMove(chat, point(400, 280));
  expect(frames.size).toBe(1); expect(offset(button, "eye-x")).toBe(0);
  paint();
  expect(offset(button, "eye-x")).toBeGreaterThan(0); expect(offset(button, "eye-y")).toBeGreaterThan(0);
  expect(offset(button, "eye-x")).toBeLessThanOrEqual(4); expect(frames.size).toBe(0);
  fireEvent.pointerMove(chat, point(10, 10)); paint();
  expect(offset(button, "eye-x")).toBeLessThan(0); expect(offset(button, "eye-y")).toBeLessThan(0);
  fireEvent.pointerLeave(chat); paint();
  expect([offset(button, "eye-x"), offset(button, "eye-y")]).toEqual([0, 0]);
  expect(renders).toHaveBeenCalledTimes(commits);
});

it.each(["mouse", "touch"])("bounds a %s drag, ignores other pointers and releases on cancellation", pointerType => {
  const { button, paint, rect, size, resized } = setup();
  fireEvent.pointerDown(button, point(200, 130, 7, pointerType));
  expect(button.setPointerCapture).toHaveBeenCalledWith(7);
  fireEvent.pointerMove(button, point(999, 999, 9, pointerType)); paint();
  expect(offset(button, "x")).toBe(0);
  fireEvent.pointerMove(button, point(999, 999, 7, pointerType)); paint();
  expect(offset(button, "x")).toBeGreaterThan(35); expect(offset(button, "y")).toBeGreaterThan(5);
  expect(button.getBoundingClientRect().right).toBeLessThanOrEqual(rect().right);
  expect(button.getBoundingClientRect().bottom).toBeLessThanOrEqual(rect().bottom);
  fireEvent.pointerCancel(button, point(999, 999, 7, pointerType));
  const x = offset(button, "x");
  fireEvent.pointerMove(button, point(-999, -999, 7, pointerType)); paint();
  expect(offset(button, "x")).toBe(x);
  size.width = 100; size.height = 90; resized(); paint();
  expect(button.getBoundingClientRect().right).toBeLessThanOrEqual(rect().right);
  expect(button.getBoundingClientRect().bottom).toBeLessThanOrEqual(rect().bottom);
});

it("keeps the last sample when a drag ends before paint and lets a fresh tap recenter", () => {
  const { button, frames } = setup();
  fireEvent.pointerDown(button, point(200, 130));
  fireEvent.pointerMove(button, point(230, 140));
  fireEvent.pointerUp(button, point(230, 140)); fireEvent.click(button, { detail: 1 });
  expect(button.releasePointerCapture).toHaveBeenCalledWith(1);
  expect(frames.size).toBe(0);
  expect([offset(button, "x"), offset(button, "y")]).toEqual([30, 10]);
  fireEvent.pointerDown(button, point(230, 140));
  fireEvent.pointerUp(button, point(230, 140)); fireEvent.click(button, { detail: 1 });
  expect([offset(button, "x"), offset(button, "y")]).toEqual([0, 0]);
});

it("hops for composer input only, without reading the event payload or the draft", () => {
  const { button, input } = setup();
  fireEvent.input(screen.getByRole("textbox", { name: "Search" }));
  fireEvent.input(screen.getByRole("textbox", { name: "Other chat" }));
  fireEvent.keyDown(input, { key: "Shift" }); fireEvent.change(input);
  expect(button.hasAttribute("data-hopping")).toBe(false);
  // The editor's own React change plugin reads its value on bubbling input. Isolate
  // the companion listener on the textarea so this assertion measures only it.
  const value = vi.spyOn(input as HTMLTextAreaElement, "value", "get");
  const event = new InputEvent("input");
  const data = vi.spyOn(event, "data", "get");
  input.dispatchEvent(event);
  expect(button.hasAttribute("data-hopping")).toBe(true);
  expect(data).not.toHaveBeenCalled(); expect(value).not.toHaveBeenCalled();
  vi.advanceTimersByTime(600);
  expect(button.hasAttribute("data-hopping")).toBe(false);
  fireEvent.input(input);
  expect(button.hasAttribute("data-hopping")).toBe(true);
});

it("honors reduced motion on mount and at runtime, without disabling manual movement", () => {
  const { button, input, chat, frames, paint, media } = setup(true);
  fireEvent.input(input); fireEvent.pointerMove(chat, point(400, 280));
  expect(button.hasAttribute("data-hopping")).toBe(false); expect(frames.size).toBe(0);
  fireEvent.keyDown(button, { key: "ArrowLeft" }); expect(offset(button, "x")).toBeLessThan(0);
  media.matches = false; media.dispatchEvent(new Event("change"));
  fireEvent.input(input); fireEvent.pointerMove(chat, point(400, 280)); paint();
  expect(button.hasAttribute("data-hopping")).toBe(true); expect(offset(button, "eye-x")).toBeGreaterThan(0);
  fireEvent.pointerMove(chat, point(10, 10));
  media.matches = true; media.dispatchEvent(new Event("change"));
  expect(button.hasAttribute("data-hopping")).toBe(false); expect(frames.size).toBe(0);
  expect([offset(button, "eye-x"), offset(button, "eye-y")]).toEqual([0, 0]);
});

it("cleans up a queued frame, active hop, and listeners on unmount", () => {
  const { input, chat, frames, disconnect, unmount } = setup();
  fireEvent.input(input); fireEvent.pointerMove(chat, point(300, 100));
  expect(frames.size).toBe(1); expect(vi.getTimerCount()).toBeGreaterThan(0);
  unmount();
  expect(disconnect).toHaveBeenCalled();
  fireEvent.input(input); fireEvent.pointerMove(chat, point(320, 100));
  expect(vi.getTimerCount()).toBe(0); expect(frames.size).toBe(0);
});
