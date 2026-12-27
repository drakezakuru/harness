// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import ShiftPanel from "../../src/renderer/quality/ShiftPanel";
import { collectChecks } from "../../src/renderer/quality/checks";
import { PASS_INTERVAL_MS, recordPass, startShift, stopShift, type Observation } from "../../src/renderer/quality/shift";
const { hook } = vi.hoisted(() => ({ hook: vi.fn() }));
vi.mock("../../src/renderer/quality/useQualityShift", () => ({ markQualityShiftLifecycle: () => {}, markQualityShiftRenderEntry: () => {}, useQualityShift: hook }));
const at = Date.UTC(2026, 10, 30, 14, 30);
const sample: Observation[] = [
  { id: "language", status: "pass", detail: "en" },
  { id: "labels", status: "fail", detail: "named:2/3" },
  { id: "layout", status: "skip", detail: "unmeasured" },
];
function setup() {
  return { shift: null, proposal: null, launch: vi.fn(), cancelProposal: vi.fn(), stop: vi.fn(), clear: vi.fn(), checkNow: vi.fn(), open: false, setOpen: vi.fn(), now: at, storageAvailable: true, persistenceError: null };
}
const view = () => <LanguageProvider><ShiftPanel /></LanguageProvider>;
beforeEach(() => { localStorage.clear(); hook.mockReset(); });
afterEach(() => {
  cleanup(); document.body.replaceChildren(); document.documentElement.removeAttribute("lang");
  Reflect.deleteProperty(document.documentElement, "clientWidth"); Reflect.deleteProperty(document.documentElement, "scrollWidth");
  Reflect.deleteProperty(document, "visibilityState"); vi.restoreAllMocks();
});

describe("local shift panel", () => {
  it("renders nothing without a request and never starts by parsing or pressing Enter in a field", () => {
    const api = setup();
    hook.mockReturnValue(api); const ui = render(view()); expect(ui.container.childElementCount).toBe(0);
    hook.mockReturnValue({ ...api, proposal: { objective: "", minutes: 60 } }); ui.rerender(view());
    const goal = screen.getByRole("textbox", { name: "Objective" }), duration = screen.getByRole("spinbutton", { name: "Duration (min)" });
    expect(document.activeElement).toBe(goal); expect((goal as HTMLInputElement).value).toBe("Review this Studio workspace");
    expect(screen.getByText(/saves a checkpoint.*objective, deadline and check results/i)).toBeTruthy();
    expect(screen.getByText(/survives reload.*may be lost when.*closed/i)).toBeTruthy();
    expect(screen.getByText(/keep this window open and in front.*not replayed.*no model calls or automatic edits/i)).toBeTruthy();
    fireEvent.change(goal, { target: { value: "  Check Studio labels  " } }); fireEvent.change(duration, { target: { value: "45" } });
    expect(screen.getByText(/estimated end/i).querySelector("time")?.dateTime).toBe(new Date(at + 45 * 60_000).toISOString());
    expect(fireEvent.keyDown(goal, { key: "Enter" })).toBe(false); expect(fireEvent.keyDown(duration, { key: "Enter" })).toBe(false);
    expect(api.launch).not.toHaveBeenCalled();
    const start = screen.getByRole("button", { name: "Start local QA" }); expect(start.getAttribute("type")).toBe("button");
    fireEvent.click(start); expect(api.launch).toHaveBeenCalledExactlyOnceWith("Check Studio labels", 45);
  });

  it("prevents invalid starts, allows cancellation, and returns focus to the opener", () => {
    const api = setup(), before = document.createElement("button"); document.body.append(before); before.focus();
    hook.mockReturnValue({ ...api, proposal: { objective: "Review", minutes: 1 } }); render(view());
    const goal = screen.getByRole("textbox", { name: "Objective" }), duration = screen.getByRole("spinbutton"), start = screen.getByRole("button", { name: "Start local QA" }) as HTMLButtonElement;
    fireEvent.change(goal, { target: { value: " " } }); expect(start.disabled).toBe(true); expect(goal.getAttribute("aria-invalid")).toBe("true");
    fireEvent.change(goal, { target: { value: "https://private.example/goal" } }); expect(start.disabled).toBe(true);
    fireEvent.change(goal, { target: { value: "Review Studio" } });
    for (const value of ["0", "181", "1.5", ""]) { fireEvent.change(duration, { target: { value } }); expect(start.disabled).toBe(true); fireEvent.click(start); }
    expect(api.launch).not.toHaveBeenCalled(); fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(api.cancelProposal).toHaveBeenCalledOnce(); expect(document.activeElement).toBe(before);
  });

  it("shows localized Russian consent, draft default and unavailable storage without promising persistence", () => {
    localStorage.setItem("harness.studio.language.v1", "ru"); const api = setup();
    hook.mockReturnValue({ ...api, storageAvailable: false, proposal: { objective: "", minutes: 10 } }); render(view());
    expect((screen.getByRole("textbox", { name: "Цель" }) as HTMLInputElement).value).toBe("Проверить эту рабочую область Studio");
    expect(screen.getByText(/Локальное хранилище недоступно/)).toBeTruthy(); expect(screen.queryByText(/сохраняется контрольная точка/)).toBeNull();
    expect(screen.getByText(/Без вызовов моделей/)).toBeTruthy(); expect(screen.getByRole("button", { name: "Начать локальную проверку" })).toBeTruthy();
  });

  it.each(["en", "ru"])("shows hours for a long shift and keeps the countdown out of live announcements (%s)", language => {
    localStorage.setItem("harness.studio.language.v1", language);
    const shift = startShift("Check labels", 180, at);
    const api = setup();
    const output = (value: string) => language === "ru" ? `Осталось ${value}` : `${value} remaining`;
    hook.mockReturnValue({ ...api, shift, now: at }); const ui = render(view());
    const timer = screen.getByRole("timer");
    expect(timer.textContent).toBe(output("3:00:00"));
    expect(timer.closest('[aria-live="polite"], [aria-live="assertive"], [role="status"], [role="log"]')).toBeNull();
    for (const [left, value] of [[3600, "1:00:00"], [3599, "59:59"], [9, "0:09"]] as const) {
      hook.mockReturnValue({ ...api, shift, now: shift.deadline - left * 1000 }); ui.rerender(view());
      expect(timer.textContent).toBe(output(value));
    }
  });

  it("keeps Stop, locked goal, remaining time and last real check in the collapsed view", () => {
    const api = setup(), shift = recordPass(startShift("Review Studio", 10, at), sample, at);
    hook.mockReturnValue({ ...api, shift, now: at + 62_000 }); const ui = render(view());
    const toggle = screen.getByRole("button", { name: /Local QA Active/i }); expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(screen.getByText("Review Studio")).toBeTruthy(); expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.getByText("8:58 remaining")).toBeTruthy(); expect(screen.getByText(/Last check:/).querySelector("time")?.dateTime).toBe(new Date(at).toISOString());
    fireEvent.click(toggle); expect(api.setOpen).toHaveBeenCalledExactlyOnceWith(true);
    hook.mockReturnValue({ ...api, shift, open: true, now: at + 70_000 }); ui.rerender(view());
    const check = screen.getByRole("button", { name: "Check now" }); expect((check as HTMLButtonElement).disabled).toBe(true); fireEvent.click(check); expect(api.checkNow).not.toHaveBeenCalled();
    hook.mockReturnValue({ ...api, shift, open: true, now: at + PASS_INTERVAL_MS }); ui.rerender(view());
    fireEvent.click(screen.getByRole("button", { name: "Check now" })); expect(api.checkNow).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Stop local QA" })); expect(api.stop).toHaveBeenCalledOnce(); expect(document.activeElement).toBe(toggle);
    hook.mockReturnValue({ ...api, shift: stopShift(shift, at + PASS_INTERVAL_MS), open: true, now: at + 90 * 60_000 }); ui.rerender(view());
    expect(screen.queryByRole("button", { name: "Stop local QA" })).toBeNull(); expect(screen.queryByText(/remaining$/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Clear local checkpoint" })); expect(api.clear).toHaveBeenCalledOnce();
  });

  it.each(["en", "ru"])("keeps a failed stop or clear visible until storage recovers (%s)", language => {
    localStorage.setItem("harness.studio.language.v1", language);
    const ru = language === "ru", api = setup(), shift = stopShift(startShift("Review Studio", 10, at), at + 1000);
    hook.mockReturnValue({ ...api, shift, storageAvailable: false, persistenceError: "save" }); const ui = render(view());
    expect(screen.getByRole("alert").textContent).toMatch(ru ? /остановлена.*не удалось сохранить.*старая активная/ : /stopped in this window.*not saved.*older active/i);
    hook.mockReturnValue({ ...api, shift, open: true, storageAvailable: false, persistenceError: "clear" }); ui.rerender(view());
    expect(screen.getByRole("alert").textContent).toMatch(ru ? /не удалось удалить.*старая запись/i : /could not clear.*older checkpoint/i);
    expect(screen.getByText(shift.objective)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: ru ? "Удалить локальную контрольную точку" : "Clear local checkpoint" }));
    expect(api.clear).toHaveBeenCalledOnce(); expect(screen.getByRole("alert")).toBeTruthy();
    hook.mockReturnValue(api); ui.rerender(view()); expect(ui.container.childElementCount).toBe(0);
  });

  it("localizes completed evidence and does not create runs for the missed interval", () => {
    localStorage.setItem("harness.studio.language.v1", "ru");
    const shift = stopShift(recordPass(startShift("Review Studio", 10, at), [
      { id: "language", status: "fail", detail: "unsupported" }, { id: "labels", status: "pass", detail: "named:1/1" }, { id: "layout", status: "fail", detail: "width:801/800" },
    ], at), at + 2 * PASS_INTERVAL_MS);
    hook.mockReturnValue({ ...setup(), shift, open: true, now: at + 60 * 60_000 }); render(view());
    expect(screen.getByText("Завершена")).toBeTruthy(); expect(screen.getByText("Циклов проверки: 1")).toBeTruthy();
    expect(screen.getByText("Исходный срок:").querySelector("time")?.dateTime).toBe(new Date(at + 2 * PASS_INTERVAL_MS).toISOString());
    for (const text of ["Ожидался en или ru.", "Видимые кнопки с названием: 1/1.", "Страница: 801 пкс · область просмотра: 800 пкс."]) expect(screen.getByText(text)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Остановить локальную проверку" })).toBeNull(); expect(screen.queryByRole("button", { name: "Проверить сейчас" })).toBeNull();
  });

  it("summarizes real evidence and compacted history, without emitting untrusted detail or invented runs", () => {
    const api = setup(); let shift = startShift("Review Studio", 120, at);
    for (let n = 0; n < 10; n++) shift = recordPass(shift, sample, at + n * PASS_INTERVAL_MS);
    shift = recordPass(shift, [{ id: "labels", status: "skip", detail: "private-text" }], at + 10 * PASS_INTERVAL_MS);
    hook.mockReturnValue({ ...api, shift, open: true, now: at + 10 * PASS_INTERVAL_MS }); render(view());
    expect(screen.getByText("Document language: en.")).toBeTruthy(); expect(screen.getByText("Page width could not be measured.")).toBeTruthy();
    expect(screen.getByText("No measurement details saved.")).toBeTruthy(); expect(screen.queryByText(/private-text|labels\.skip/)).toBeNull();
    expect(screen.getByText(/Earlier failure remains open: Visible buttons with names: 2\/3/)).toBeTruthy();
    expect(screen.getByText("Check runs: 11")).toBeTruthy(); expect(screen.getByText("Passed: 10 · Failed: 10 · Skipped: 11")).toBeTruthy();
    expect(screen.getByText("Earlier runs included in totals: 3.")).toBeTruthy();
    const history = screen.getByText("Recent runs (8)").closest("details")!; fireEvent.click(within(history).getByText("Recent runs (8)"));
    expect(within(history).getAllByRole("listitem")).toHaveLength(8);
    expect(history.querySelector("li time")?.getAttribute("datetime")).toBe(new Date(at + 10 * PASS_INTERVAL_MS).toISOString());
  });
});

function surface(content: string) {
  const root = document.createElement("main"); root.className = "studio-shell"; root.innerHTML = content; document.body.append(root);
  document.documentElement.lang = "en";
  Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
  return root;
}
function sizes(width = 800, viewport = 800) {
  Object.defineProperty(document.documentElement, "scrollWidth", { configurable: true, value: width });
  Object.defineProperty(document.documentElement, "clientWidth", { configurable: true, value: viewport });
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 32, 24));
}

describe("read-only fixed local Studio observations", () => {
  it("skips unavailable, background and unmeasurable surfaces instead of assuming success", () => {
    expect(collectChecks(document).map(o => o.status)).toEqual(["skip", "skip", "skip"]);
    expect(collectChecks(document.implementation.createHTMLDocument("detached")).map(o => o.status)).toEqual(["skip", "skip", "skip"]);
    const root = surface("<button>Open</button>");
    expect(collectChecks(document)).toEqual([sample[0], { id: "labels", status: "skip", detail: "no-buttons" }, sample[2]]);
    root.hidden = true; expect(collectChecks(document).every(o => o.detail === "studio-unavailable")).toBe(true);
    root.hidden = false; Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    expect(collectChecks(document).every(o => o.status === "skip")).toBe(true);
  });

  it("checks actual html lang and document widths, without storing private page text or changing the page", () => {
    surface('<button aria-label="private label">private content</button>'); sizes(811, 810); document.documentElement.lang = "en-private";
    const before = document.body.innerHTML, store = vi.spyOn(Storage.prototype, "setItem"), focus = vi.spyOn(HTMLElement.prototype, "focus");
    expect(collectChecks(document)).toEqual([
      { id: "language", status: "fail", detail: "unsupported" }, { id: "labels", status: "pass", detail: "named:1/1" }, { id: "layout", status: "fail", detail: "width:811/810" },
    ]);
    expect(document.body.innerHTML).toBe(before); expect(store).not.toHaveBeenCalled(); expect(focus).not.toHaveBeenCalled();
    document.documentElement.removeAttribute("lang"); expect(collectChecks(document)[0]?.detail).toBe("missing");
    document.documentElement.lang = "ru"; expect(collectChecks(document)[0]).toEqual({ id: "language", status: "pass", detail: "ru" });
  });

  it("counts rendered enabled controls only, respecting hidden names, reference labels and closed disclosures", () => {
    surface(`<button><svg aria-hidden="true"><title>decorative text</title></svg></button>
      <button><span hidden>hidden name</span></button>
      <button aria-labelledby="name"><svg /></button><span id="name" hidden>private label</span>
      <button title="private tooltip"><svg /></button><div role="button">private title</div>
      <button><img alt="private alt" /></button><details><summary>Open</summary><button /></details>
      <div hidden><button /></div><button disabled></button><div inert><button /></div><div style="display:none"><button /></div>
      <div aria-hidden="true"><button /></div><div style="visibility:hidden"><button /></div><div style="opacity:0"><button /></div>
      <iframe title="Unrelated preview"></iframe>`); sizes(); const outside = document.createElement("button"); document.body.append(outside);
    expect(collectChecks(document)[1]).toEqual({ id: "labels", status: "fail", detail: "named:5/7" });
    expect(JSON.stringify(collectChecks(document))).not.toMatch(/private|decorative|Unrelated/);
  });

  it("keeps unresolved shell failures across Studio and unrelated modal dialogs without inspecting their buttons", () => {
    const root = surface('<button></button><iframe title="preview"></iframe>'); sizes(805, 800);
    root.querySelector("iframe")!.contentDocument!.body.innerHTML = "<button>Unrelated name</button>";
    const first = collectChecks(document);
    expect(first[1]).toEqual({ id: "labels", status: "fail", detail: "named:0/1" });
    const shift = recordPass(startShift("Review names", 30, at), first, at);
    const drawer = document.createElement("div"); drawer.setAttribute("role", "dialog"); drawer.setAttribute("aria-modal", "true"); drawer.innerHTML = "<button>Close</button>"; root.append(drawer);
    const blocked = [{ id: "language", status: "pass", detail: "en" }, { id: "labels", status: "skip", detail: "modal-active" }, { id: "layout", status: "fail", detail: "width:805/800" }];
    const seen = collectChecks(document); expect(seen).toEqual(blocked);
    const next = recordPass(shift, seen, at + PASS_INTERVAL_MS);
    expect(next.byCheck.labels?.detail).toBe("modal-active"); expect(next.unresolved.labels).toEqual(shift.unresolved.labels);
    hook.mockReturnValue({ ...setup(), shift: next, open: true }); render(view());
    expect(screen.getByText("A dialog is open. Studio buttons were not checked.")).toBeTruthy();
    expect(screen.getByText(/Earlier failure remains open/)).toBeTruthy();
    drawer.remove();
    const other = document.createElement("dialog"); other.open = true; other.setAttribute("aria-modal", "true"); other.innerHTML = "<button>Elsewhere</button>"; document.body.append(other);
    expect(collectChecks(document)).toEqual(blocked);
    other.hidden = true; expect(collectChecks(document)).toEqual(first);
    other.hidden = false; other.open = false; expect(collectChecks(document)).toEqual(first);
  });

  it("handles visibility at the leaf while never restoring display:none, hidden or inert descendants", () => {
    surface(`<div style="visibility:hidden"><button style="visibility:visible"><span style="visibility:hidden">not a name</span></button>
      <button style="visibility:visible"><span style="visibility:hidden"><i style="visibility:visible">Restored name</i></span></button>
      <button>Inherited hidden</button></div>
      <div style="display:none"><button style="visibility:visible">Not rendered</button></div>
      <div hidden><button style="visibility:visible">Hidden</button></div><div inert><button style="visibility:visible">Inert</button></div>`); sizes();
    expect(collectChecks(document)[1]).toEqual({ id: "labels", status: "fail", detail: "named:1/2" });
  });

  it("bounds label work and never calls a partial sample a complete pass", () => {
    const root = surface("<button>Name</button>".repeat(129)); sizes();
    expect(collectChecks(document)[1]).toEqual({ id: "labels", status: "skip", detail: "named:128/128:limited" });
    root.firstElementChild!.replaceChildren(); expect(collectChecks(document)[1]).toEqual({ id: "labels", status: "fail", detail: "named:127/128:limited" });
  });
});
