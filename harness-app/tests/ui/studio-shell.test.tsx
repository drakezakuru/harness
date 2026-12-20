// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import StudioShell from "../../src/renderer/shell/StudioShell";
import type { Approval } from "../../src/renderer/studio";
import AgentFace from "../../src/renderer/components/AgentFace";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";

function SwitchLanguage() {
  const { language, setLanguage } = useI18n();
  return <button onClick={() => setLanguage(language === "en" ? "ru" : "en")}>Switch language</button>;
}

function fixture() {
  const tasks = [
    { id: "t1", title: "Типографика", updated: Date.now(), running: true, folderId: "f1", agents: [{ name: "Atlas", status: "running" }] },
    { id: "t2", title: "Контраст", updated: Date.now() - 1000, running: false, folderId: "f1", agents: [] },
    { id: "t3", title: "Инспектор", updated: Date.now(), running: false, folderId: "f2", agents: [] },
  ];
  return {
    threads: tasks, thread: tasks[0], folderId: "f1", folderName: "Дизайн", folders: [{ id: "f1", name: "Дизайн" }, { id: "f2", name: "Прототипы" }],
    pinned: ["t2"], sidebar: true, tab: null as string | null, tabs: [] as string[], palette: false, settings: null as string | null, notice: null,
    native: false, info: { profile: "configured", operations: ["do.not.expose"] }, canBack: true, canForward: false,
    approval: null as Approval | null,
    toggleSidebar: vi.fn(), togglePane: vi.fn(), hidePane: vi.fn(), openTab: vi.fn(), setPalette: vi.fn(),
    openSettings: vi.fn(), closeSettings: vi.fn(), newThread: vi.fn(), selectThread: vi.fn(), pinThread: vi.fn(), requestStopThread: vi.fn(),
    selectFolder: vi.fn(), chooseFolder: vi.fn(), forgetFolder: vi.fn(), clearNotice: vi.fn(), goBack: vi.fn(), goForward: vi.fn(), preview: vi.fn(),
  };
}
let state: ReturnType<typeof fixture>;
let cycleState: { runs: Array<{ cycle: string; folderId: string; state: string; pendingQuestions: unknown[]; pendingPermission: unknown; pendingPlan: unknown; goal: string }> } | null;
vi.mock("../../src/renderer/studio", () => ({ useStudio: () => state }));
vi.mock("../../src/renderer/cycle/store", () => ({ useOptionalCycle: () => cycleState }));
vi.mock("../../src/renderer/shell/ConversationPane", () => ({ default: () => <textarea aria-label="Draft" /> }));
vi.mock("../../src/renderer/shell/RightTabbedPane", () => ({ default: () => <section>Inspector tabs</section> }));
vi.mock("../../src/renderer/settings/SettingsView", () => ({ default: () => <dialog open aria-label="Settings"><input aria-label="Preference" /></dialog> }));

function viewport(width: number) {
  Object.defineProperty(window, "innerWidth", { value: width, configurable: true });
  act(() => { window.dispatchEvent(new Event("resize")); });
}
beforeEach(() => { localStorage.clear(); state = fixture(); cycleState = null; viewport(1280); });
afterEach(cleanup);

describe("Studio shell", () => {
  it("shows folder-filtered pinned and recent threads without losing project navigation", () => {
    render(<StudioShell />);
    const projects = within(screen.getByRole("region", { name: "Projects" }));
    expect(projects.getByRole("button", { name: /^Дизайн$/ }).querySelector(".st-count")?.textContent).toBe("2");
    expect(projects.getByRole("button", { name: /^Прототипы$/ }).querySelector(".st-count")?.textContent).toBe("1");
    const tasks = within(screen.getByRole("region", { name: "Tasks" }));
    fireEvent.click(projects.getByRole("button", { name: "Прототипы" }));
    expect(state.selectFolder).toHaveBeenCalledWith("f2");
    expect(tasks.getByText("Pinned")).toBeTruthy();
    expect(tasks.getByText("Running")).toBeTruthy();
    expect(tasks.queryByText("Инспектор")).toBeNull();
    fireEvent.click(tasks.getByRole("button", { name: "Контраст" }));
    expect(state.selectThread).toHaveBeenCalledWith("t2");
    fireEvent.click(tasks.getByRole("button", { name: /Unpin.*Контраст/i }));
    expect(state.pinThread).toHaveBeenCalledWith("t2");
    fireEvent.click(tasks.getByRole("button", { name: "Search tasks" }));
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "контр" } });
    expect(tasks.queryByText("Типографика")).toBeNull();
    expect(tasks.getByText("Контраст")).toBeTruthy();
  });

  it("routes Automations and Plugins & skills to existing settings sections and keeps palette off navigation", () => {
    render(<StudioShell />);
    const projects = within(screen.getByRole("region", { name: "Projects" }));
    const tasks = within(screen.getByRole("region", { name: "Tasks" }));
    const workspace = within(screen.getByRole("navigation", { name: "Workspace" }));
    fireEvent.click(workspace.getByRole("button", { name: /Automations/ }));
    expect(state.openSettings).toHaveBeenCalledWith("general");
    fireEvent.click(workspace.getByRole("button", { name: /Plugins & skills/ }));
    expect(state.openSettings).toHaveBeenCalledWith("skills");
    expect(projects.getByRole("heading", { name: "Projects" })).toBeTruthy();
    expect(tasks.getByRole("heading", { name: "Tasks" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Search commands" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Nodes/ })).toBeNull();
  });

  it("keeps cycle waiting status at project scope rather than assigning it to a local task", () => {
    cycleState = { runs: [{ cycle: "cycle-waiting", folderId: "f2", state: "waiting_plan", pendingQuestions: [], pendingPermission: null,
      pendingPlan: { plan_id: "p1" }, goal: "Review the prototype" }] };
    state.folderId = "f2";
    render(<LanguageProvider><SwitchLanguage /><StudioShell /></LanguageProvider>);
    fireEvent.click(screen.getByRole("button", { name: "Switch language" }));
    const projects = within(screen.getByRole("region", { name: "Проекты" }));
    const row = projects.getByRole("button", { name: /^Прототипы$/ });
    expect(row.textContent).toContain("1");
    expect(projects.getByRole("status").textContent).toBe("Ждёт решения");
    const tasks = within(screen.getByRole("region", { name: "Задачи" }));
    expect(screen.getByRole("region", { name: "Задачи" }).querySelectorAll(".st-thread .st-waiting-badge")).toHaveLength(0);
    expect(screen.getByText("Review the prototype")).toBeTruthy();
  });
  it("keeps exactly one accessible folder chooser in either language, empty or populated", () => {
    const folders = state.folders; state.folders = [];
    const app = <LanguageProvider><SwitchLanguage /><StudioShell /></LanguageProvider>;
    const view = render(app);
    fireEvent.click(screen.getByRole("button", { name: "Choose folder" }));
    expect(state.chooseFolder).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Switch language" }));
    const projects = within(screen.getByRole("region", { name: "Проекты" }));
    fireEvent.click(projects.getByRole("button", { name: "Выбрать папку" }));
    state.folders = folders; view.rerender(<LanguageProvider><SwitchLanguage /><StudioShell /></LanguageProvider>);
    fireEvent.click(projects.getByRole("button", { name: "Выбрать папку" }));
    expect(projects.getByRole("button", { name: /^Прототипы$/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Switch language" }));
    fireEvent.click(screen.getByRole("button", { name: "Choose folder" }));
    expect(state.chooseFolder).toHaveBeenCalledTimes(4);
  });

  it("localizes elapsed time and keeps palette search bilingual without changing user titles", async () => {
    state.threads[1]!.updated = Date.now() - 21 * 60000;
    const app = () => <LanguageProvider><SwitchLanguage /><StudioShell /></LanguageProvider>;
    const view = render(app());
    const row = screen.getByRole("button", { name: "Контраст" });
    expect(row.getAttribute("aria-description")).toBe("21 minutes ago");
    fireEvent.click(screen.getByRole("button", { name: "Switch language" }));
    expect(screen.getByRole("button", { name: "Контраст" })).toBe(row);
    expect(row.getAttribute("aria-description")).toBe("21 минуту назад");
    expect(row.textContent).toMatch(/21\s*мин/);
    expect(screen.getByRole("button", { name: "Типографика · В работе" })).toBeTruthy();
    state.palette = true; view.rerender(app());
    const dialog = within(await screen.findByRole("dialog", { name: "Палитра команд" }));
    const input = dialog.getByRole("combobox", { name: "Поиск команд, проектов и тредов" });
    fireEvent.change(input, { target: { value: "toggle inspector" } });
    expect(dialog.getByRole("option", { name: /Переключить инспектор/ })).toBeTruthy();
    fireEvent.change(input, { target: { value: "do.not.expose" } });
    expect(dialog.getByRole("status").textContent).toBe("Ничего не найдено");
    expect(dialog.getByRole("listbox", { name: "Результаты поиска" })).toBeTruthy();
  });

  it("opens command palette by Ctrl+K with focus restoration", async () => {
    const view = render(<StudioShell />);
    const trigger = screen.getByRole("textbox", { name: "Draft" });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "k", ctrlKey: true, code: "KeyK" });
    expect(state.setPalette).toHaveBeenCalledWith(true);
    state.palette = true;
    view.rerender(<StudioShell />);
    const dialog = within(await screen.findByRole("dialog", { name: /Command Palette/i }));
    const input = dialog.getByRole("combobox");
    expect(document.activeElement).toBe(input);
    fireEvent.keyDown(input, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(dialog.getByRole("button", { name: "Close palette" }));
    fireEvent.keyDown(document.activeElement!, { key: "Tab" });
    expect(document.activeElement).toBe(input);
    fireEvent.change(input, { target: { value: "do.not.expose" } });
    expect(dialog.queryAllByRole("option")).toHaveLength(0);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(state.setPalette).not.toHaveBeenCalledWith(false);
    fireEvent.change(input, { target: { value: "пРоТоТиПы" } });
    expect(dialog.getByRole("option", { name: /Прототипы/ })).toBeTruthy();
    fireEvent.change(input, { target: { value: "Инспектор" } });
    expect(dialog.getByRole("option", { name: /Toggle inspector/ })).toBeTruthy();
    const result = dialog.getByRole("option", { name: /Инспектор.*Thread/i });
    fireEvent.keyDown(input, { key: "End" });
    expect(input.getAttribute("aria-activedescendant")).toBe(result.id);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(state.selectThread).toHaveBeenCalledWith("t3");
    expect(state.setPalette).toHaveBeenCalledWith(false);
    state.palette = false;
    view.rerender(<StudioShell />);
    expect(document.activeElement).toBe(trigger);
  });

  it("offers only demo preview in the browser and a workspace preview for a selected native folder", async () => {
    state.palette = true; state.folderId = "";
    const view = render(<StudioShell />);
    const input = await screen.findByRole("combobox");
    fireEvent.change(input, { target: { value: "diff" } });
    const demo = screen.getByRole("option", { name: /Example diff/ });
    fireEvent.click(demo);
    expect(state.preview).toHaveBeenCalledOnce();
    state.native = true;
    view.rerender(<StudioShell />);
    expect(screen.queryByRole("option", { name: /diff/i })).toBeNull();
    state.folderId = "f1";
    view.rerender(<StudioShell />);
    fireEvent.click(screen.getByRole("option", { name: /Preview diff/i }));
    expect(state.preview).toHaveBeenCalledTimes(2);
  });

  it("supports modified shortcuts in editors, leaves plain input and dialog shortcuts alone", async () => {
    const view = render(<StudioShell />);
    const editor = screen.getByRole("textbox", { name: "Draft" });
    fireEvent.keyDown(editor, { key: "л", code: "KeyK" });
    fireEvent.keyDown(editor, { key: "л", code: "KeyK", ctrlKey: true, altKey: true });
    expect(state.setPalette).not.toHaveBeenCalled();
    fireEvent.keyDown(editor, { key: "л", code: "KeyK", ctrlKey: true });
    expect(state.setPalette).toHaveBeenCalledExactlyOnceWith(true);
    fireEvent.keyDown(editor, { key: "n" });
    fireEvent.keyDown(editor, { key: "1" });
    fireEvent.keyDown(editor, { key: "N", ctrlKey: true, altKey: true });
    expect(state.newThread).not.toHaveBeenCalled();
    fireEvent.keyDown(editor, { key: "N", ctrlKey: true });
    fireEvent.keyDown(editor, { key: "K", metaKey: true });
    fireEvent.keyDown(editor, { key: "b", ctrlKey: true });
    fireEvent.keyDown(editor, { key: "j", ctrlKey: true });
    expect(state.newThread).toHaveBeenCalledTimes(1);
    expect(state.setPalette).toHaveBeenCalledWith(true);
    expect(state.toggleSidebar).toHaveBeenCalledTimes(1);
    expect(state.togglePane).toHaveBeenCalledTimes(1);
    state.palette = true;
    view.rerender(<StudioShell />);
    const search = await screen.findByRole("combobox");
    fireEvent.keyDown(search, { key: "n", ctrlKey: true });
    fireEvent.keyDown(search, { key: "Escape" });
    expect(state.setPalette).toHaveBeenCalledWith(false);
    state.palette = false;
    state.settings = "appearance";
    view.rerender(<StudioShell />);
    const control = await screen.findByRole("textbox", { name: "Preference" });
    fireEvent.keyDown(control, { key: "n", ctrlKey: true });
    fireEvent.keyDown(control, { key: "Escape" });
    expect(state.newThread).toHaveBeenCalledTimes(1);
    expect(state.closeSettings).not.toHaveBeenCalled(); // SettingsView owns its native dialog.
  });

  it("keeps AltGraph from triggering the Ctrl+Alt+B pane shortcut", () => {
    render(<StudioShell />);
    const event = new KeyboardEvent("keydown", { key: "b", code: "KeyB", ctrlKey: true, altKey: true, bubbles: true });
    Object.defineProperty(event, "getModifierState", { value: (name: string) => name === "AltGraph" });
    fireEvent(document.body, event);
    expect(state.togglePane).not.toHaveBeenCalled();
  });
  it("resizes bounded panes from the keyboard and closes the inspector with Escape", () => {
    state.tab = "diff";
    state.tabs = ["diff"];
    render(<StudioShell />);
    const left = screen.getByRole("separator", { name: "Navigation width" });
    const right = screen.getByRole("separator", { name: "Inspector width" });
    expect(left.getAttribute("aria-valuenow")).toBe("264");
    expect(right.getAttribute("aria-valuenow")).toBe("380");
    // jsdom has PointerEvent but no native pointer capture implementation.
    const capture = vi.fn(), release = vi.fn();
    Object.assign(left, { setPointerCapture: capture, releasePointerCapture: release });
    fireEvent.pointerDown(left, { pointerId: 5, isPrimary: true, button: 0, clientX: 264 });
    fireEvent.pointerMove(left, { pointerId: 5, clientX: 304 });
    expect(left.getAttribute("aria-valuenow")).toBe("304");
    fireEvent.pointerUp(left, { pointerId: 5 });
    expect(capture).toHaveBeenCalledWith(5);
    expect(release).toHaveBeenCalledWith(5);
    fireEvent.keyDown(left, { key: "End" });
    expect(left.getAttribute("aria-valuenow")).toBe("360");
    fireEvent.keyDown(left, { key: "ArrowRight" });
    expect(left.getAttribute("aria-valuenow")).toBe("360");
    fireEvent.keyDown(right, { key: "Home" });
    expect(right.getAttribute("aria-valuenow")).toBe("320");
    fireEvent.keyDown(right, { key: "ArrowLeft" });
    expect(Number(right.getAttribute("aria-valuenow"))).toBeGreaterThan(320);
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(state.hidePane).toHaveBeenCalledOnce();
  });

  it("reveals a new inline approval behind an overlay above 900px and permits subsequent inspection", () => {
    viewport(920);
    state.tab = "diff"; state.tabs = ["diff"];
    const view = render(<StudioShell />);
    const editor = screen.getByRole("textbox", { name: "Draft", hidden: true });
    expect(editor.closest("[inert]")).toBeTruthy();
    state.approval = { id: "request1", source: "workspace", localOnly: true, title: "Confirm", detail: "Example changes" };
    view.rerender(<StudioShell />);
    expect(state.hidePane).toHaveBeenCalledOnce();
    expect(editor.closest("[inert]")).toBeNull(); // Visible before the child autofocus effect.
    state.tab = null;
    view.rerender(<StudioShell />);
    expect(editor.closest("[inert]")).toBeNull();
    state.tab = "diff";
    view.rerender(<StudioShell />);
    state.approval = { ...state.approval, title: "Подтвердить", detail: "Пример изменений" };
    view.rerender(<StudioShell />);
    expect(state.hidePane).toHaveBeenCalledOnce(); // Same request, translated copy: do not close the overlay again.
  });

  it("auto-hides desktop navigation below 900px, keeps it reachable and preserves the desktop setting", () => {
    render(<StudioShell />);
    viewport(820);
    expect(screen.queryByRole("region", { name: "Projects" })).toBeNull();
    expect(screen.queryByRole("separator")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Open navigation" }));
    expect(screen.getByRole("region", { name: "Projects" })).toBeTruthy();
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(screen.queryByRole("region", { name: "Projects" })).toBeNull();
    viewport(1280);
    expect(screen.getByRole("region", { name: "Projects" })).toBeTruthy();
    expect(state.toggleSidebar).not.toHaveBeenCalled();
  });
});

describe("AgentFace", () => {
  it("keeps identity color independent of status, differentiates expressions and supports decorative use", () => {
    const view = render(<AgentFace name="Atlas" status="idle" />);
    function tileColor() { return screen.getByRole("img").querySelector("rect")?.getAttribute("fill"); }
    const color = tileColor();
    expect(color).toBeTruthy();
    const states = new Set<string>();
    for (const status of ["idle", "running", "waiting", "done", "failed", "stopped"]) {
      view.rerender(<AgentFace name="Atlas" status={status} />);
      expect(tileColor()).toBe(color);
      expect(screen.getByRole("img", { name: /Atlas/ })).toBeTruthy();
      states.add(screen.getByRole("img").querySelector("g")!.innerHTML);
    }
    expect(states.size).toBeGreaterThanOrEqual(5);
    view.rerender(<AgentFace name="Atlas" decorative />);
    expect(screen.queryByRole("img")).toBeNull();
  });
});
