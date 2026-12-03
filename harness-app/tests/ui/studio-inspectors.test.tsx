// @vitest-environment jsdom
import { cleanup, fireEvent, render as renderView, screen, within } from "@testing-library/react";
import type { ReactElement } from "react";
import { ParticipantNotesProvider } from "../../src/renderer/studio/participantNotes";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DiffEntry, StudioThread, TabId } from "../../src/renderer/studio";
import RightTabbedPane from "../../src/renderer/shell/RightTabbedPane";

const render = (element: ReactElement) => renderView(element, {wrapper: ParticipantNotesProvider});
const findDiff = () => screen.findByRole("region", { name: "Diff & Sync" });

const mockStudio = vi.hoisted(() => vi.fn());
vi.mock("../../src/renderer/studio", () => ({ useStudio: mockStudio }));

const patch = ["--- a/src/view.ts", "+++ b/src/view.ts", "@@ -17,3 +39,4 @@ first", " keep", "---flag",
  "+++flag", "+extra", " return", "@@ -90 +130 @@ second", "-old tail", "+new tail", "\\ No newline at end of file", ""].join("\n");
const diffs: DiffEntry[] = [
  { path: "src/view.ts", status: "modified", unified_diff: patch },
  { path: "notes.md", status: "added" }, { path: "locked.txt", status: "conflict" },
];
const thread: StudioThread = {
  id: "review", title: "Review layout", folderId: null, updated: 0, running: false, completed: 2, total: 3,
  messages: [
    { id: "z", role: "user", text: "Review spacing" }, { id: "a", role: "tool", text: "Read local styles", agent: "Layout" },
    { id: "b", role: "assistant", text: "Layout reviewed" },
  ],
  agents: [{ name: "Layout", status: "done" }, { name: "Docs", status: "waiting" }],
};

function studio(tab: TabId | null = "diff") {
  return {
    tab, tabs: ["diff", "nodes", "swarm", "plan", "agent:Layout"] as TabId[], hidePane: vi.fn(), closeTab: vi.fn(), openTab: vi.fn(),
    thread, diffs, diffOrigin: "staging", importPatch: vi.fn(), rollbackId: "restore-test", stagingId: "local-review", setStagingId: vi.fn(), preview: vi.fn(), readStaging: vi.fn(),
    requestApply: vi.fn(), requestRollback: vi.fn(), submit: vi.fn(), native: false, info: null, folderId: "ui", folderName: "UI", openSettings: vi.fn(), stop: vi.fn(),
  };
}

function LanguageSwitch() {
  const { language, setLanguage } = useI18n();
  return <button type="button" onClick={() => setLanguage(language === "en" ? "ru" : "en")}>{language === "en" ? "Русский" : "English"}</button>;
}
function SwitchableInspector() {
  return <LanguageProvider><LanguageSwitch /><RightTabbedPane /></LanguageProvider>;
}

beforeEach(() => { mockStudio.mockReset(); localStorage.clear(); });
afterEach(cleanup);

describe("local studio inspectors", () => {
  it("opens only the requested tab and delegates switching, closing and hiding", () => {
    const state = studio(null);
    mockStudio.mockReturnValue(state);
    const view = render(<RightTabbedPane />);
    expect(screen.queryByRole("complementary")).toBeNull();
    mockStudio.mockReturnValue({ ...state, tab: "diff" });
    view.rerender(<RightTabbedPane />);
    fireEvent.click(screen.getByRole("tab", { name: "Nodes" }));
    fireEvent.click(screen.getByRole("button", { name: "Close Nodes" }));
    fireEvent.click(screen.getByRole("button", { name: "Hide inspector" }));
    expect(state.openTab).toHaveBeenCalledWith("nodes");
    expect(state.closeTab).toHaveBeenCalledWith("nodes");
    expect(state.hidePane).toHaveBeenCalledOnce();
  });

  it("keeps keyboard focus on the surviving active tab when deleting a tab from the middle", () => {
    const state = studio("nodes");
    mockStudio.mockReturnValue(state);
    render(<RightTabbedPane />);
    fireEvent.keyDown(screen.getByRole("tab", { name: "Nodes" }), { key: "Delete" });
    expect(state.closeTab).toHaveBeenCalledExactlyOnceWith("nodes");
    expect(document.activeElement).toBe(screen.getByRole("tab", { name: "Layout" }));
  });

  it("keeps the draft, text selection, diff side and selected paths when the language changes", async () => {
    const state = studio();
    mockStudio.mockReturnValue(state);
    render(<SwitchableInspector />);
    await findDiff();
    expect(screen.getByRole("complementary", { name: "Studio inspector" })).toBeTruthy();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select src/view.ts" }));
    fireEvent.click(screen.getByRole("button", { name: "Split" }));
    const line = screen.getByRole("button", { name: "src/view.ts:90 · before · old tail" });
    fireEvent.click(line);
    const input = screen.getByRole("textbox", { name: "Comment on src/view.ts:90" }) as HTMLTextAreaElement;
    const draft = "Сохранить old tail";
    fireEvent.change(input, { target: { value: draft } });
    input.setSelectionRange(10, 13);
    fireEvent.click(line);
    mockStudio.mockReturnValue({ ...state, folderName: "Та же папка" }); // Translated display name, same folder ID.
    fireEvent.click(screen.getByRole("button", { name: "Русский" }));
    const translatedInput = screen.getByRole("textbox", { name: "Комментарий к src/view.ts:90" }) as HTMLTextAreaElement;
    expect(translatedInput.value).toBe(draft);
    expect([translatedInput.selectionStart, translatedInput.selectionEnd]).toEqual([10, 13]);
    expect(screen.getByRole("button", { name: "src/view.ts:90 · до · old tail" })).toBe(line);
    expect(screen.getByRole("button", { name: "Рядом", pressed: true })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Изменения", selected: true }).title).toBe("Изменения");
    expect(screen.getByRole("checkbox", { name: "Выбрать src/view.ts", checked: true })).toBeTruthy();
    expect((screen.getByRole("checkbox", { name: "Выбрать locked.txt" }) as HTMLInputElement).disabled).toBe(true);
    expect(state.requestApply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Добавить комментарий" }));
    expect(state.submit).toHaveBeenCalledExactlyOnceWith(`src/view.ts:90 — ${draft}`);
    fireEvent.click(screen.getByRole("button", { name: "Применить выбранное · 1" }));
    expect(state.requestApply).toHaveBeenCalledExactlyOnceWith(["src/view.ts"]);
  });

  it("preserves the replay cursor and picked event while translating graph, detail and list roles", () => {
    mockStudio.mockReturnValue(studio("swarm"));
    render(<SwitchableInspector />);
    fireEvent.click(screen.getByRole("button", { name: "Hive Graph" }));
    const slider = screen.getByRole("slider", { name: "Replay position" });
    fireEvent.change(slider, { target: { value: "2" } });
    fireEvent.keyDown(screen.getByRole("button", { name: "#2 · Layout · Tool step" }), { key: "Enter" });
    fireEvent.click(screen.getByRole("button", { name: "Русский" }));
    expect(screen.getByRole("button", { name: "Граф роя", pressed: true })).toBeTruthy();
    expect(screen.getByRole("slider", { name: "Позиция повтора", value: { text: "Событие 2 из 3" } })).toBe(slider);
    expect((slider as HTMLInputElement).value).toBe("2");
    expect(screen.getByRole("button", { name: "#2 · Layout · Шаг инструмента", pressed: true })).toBeTruthy();
    expect(screen.getByText("#2 · Layout · Шаг инструмента").parentElement?.textContent).toContain("Read local styles");
    const list = within(screen.getByRole("list", { name: "Хронология треда" }));
    expect(list.getByText("Запрос")).toBeTruthy();
    expect(list.getByText("Layout · Шаг инструмента")).toBeTruthy();
    expect(list.queryByText("Layout reviewed")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "English" }));
    expect(screen.getByRole("button", { name: "#2 · Layout · Tool step", pressed: true })).toBeTruthy();
  });

  it("translates errors already on screen, including asynchronous failures", async () => {
    const state = studio();
    state.preview.mockRejectedValue(new Error("fixture"));
    state.readStaging.mockRejectedValue(new Error("fixture"));
    mockStudio.mockReturnValue(state);
    render(<SwitchableInspector />);
    await findDiff();
    fireEvent.click(screen.getByRole("button", { name: "Read staging" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Could not read the staging snapshot.");
    fireEvent.click(screen.getByRole("button", { name: "Русский" }));
    expect(screen.getByRole("alert").textContent).toBe("Не удалось прочитать снимок staging.");
    fireEvent.click(screen.getByRole("button", { name: "Предпросмотр" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Предпросмотр недоступен.");
    fireEvent.change(screen.getByLabelText("Открыть локальный .patch или .diff"), { target: { files: [new File([patch], "notes.txt")] } });
    expect(screen.getByRole("alert").textContent).toBe("Выберите файл .patch или .diff.");
    fireEvent.click(screen.getByRole("button", { name: "English" }));
    expect(screen.getByRole("alert").textContent).toBe("Choose a .patch or .diff file.");
  });

  it("numbers old and new lines from each hunk, including header-like source, and submits a local path:line note", async () => {
    const state = studio();
    mockStudio.mockReturnValue(state);
    render(<RightTabbedPane />);
    await findDiff();
    expect(screen.getByRole("button", { name: /src\/view\.ts:18 · before/ }).textContent).toContain("--flag");
    expect(screen.getByRole("button", { name: /src\/view\.ts:40 · after/ }).textContent).toContain("++flag");
    expect(screen.getByRole("button", { name: /src\/view\.ts:42 · after/ }).textContent).toContain("return");
    fireEvent.click(screen.getByRole("button", { name: "Split" }));
    const oldTail = screen.getByRole("button", { name: /src\/view\.ts:90 · before/ });
    const newTail = screen.getByRole("button", { name: /src\/view\.ts:130 · after/ });
    expect(oldTail.parentElement).toBe(newTail.parentElement);
    fireEvent.click(newTail);
    fireEvent.change(screen.getByRole("textbox", { name: "Comment on src/view.ts:130" }), { target: { value: "  Check wrapping  " } });
    fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
    expect(state.submit).toHaveBeenCalledExactlyOnceWith("src/view.ts:130 — Check wrapping");
  });

  it("handles zero-count hunks without creating coordinates for file headers, binary notices or raw fragments", async () => {
    const state = studio();
    mockStudio.mockReturnValue({ ...state, diffs: [{ path: "mixed.txt", status: "modified", unified_diff: [
      "--- a/mixed.txt", "+++ b/mixed.txt", "@@ -0,0 +1,2 @@", "+first", "+", "@@ -77,2 +110,0 @@", "-before", "-last", "\\ No newline at end of file", "+headerless", "Binary file differs", "",
    ].join("\r\n") }] });
    render(<RightTabbedPane />);
    await findDiff();
    expect(screen.getByRole("button", { name: /mixed\.txt:2 · after/ })).toBeTruthy();
    const last = screen.getByRole("button", { name: /mixed\.txt:78 · before/ });
    expect(last.textContent).toContain("last");
    expect(screen.getAllByRole("button", { name: /^mixed\.txt:\d/ })).toHaveLength(4);
    for (const text of ["+++ b/mixed.txt", "+headerless", "Binary file differs"]) expect(screen.getByText(text).closest("button")).toBeNull();
    fireEvent.click(last);
    fireEvent.change(screen.getByRole("textbox", { name: "Comment on mixed.txt:78" }), { target: { value: "Was this removed?" } });
    fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
    expect(state.submit).toHaveBeenCalledExactlyOnceWith("mixed.txt:78 — Was this removed?");
  });

  it("does not reselect stale documents when a conflict disappears or the staging context changes", async () => {
    const state = studio();
    mockStudio.mockReturnValue(state);
    const view = render(<RightTabbedPane />);
    await findDiff();
    const file = () => screen.getByRole("checkbox", { name: "Select notes.md" }) as HTMLInputElement;
    fireEvent.click(file());
    mockStudio.mockReturnValue({ ...state, diffs: [{ ...diffs[1], status: "conflict" }] });
    view.rerender(<RightTabbedPane />);
    expect(file().checked).toBe(false);
    mockStudio.mockReturnValue(state);
    view.rerender(<RightTabbedPane />);
    expect(file().checked).toBe(false);
    fireEvent.click(file());
    mockStudio.mockReturnValue({ ...state, stagingId: "next-local-snapshot" });
    view.rerender(<RightTabbedPane />);
    expect(file().checked).toBe(false);
    expect(state.requestApply).not.toHaveBeenCalled();
  });

  it("requires fresh selection for a different folder even if its display name is identical", async () => {
    const state = studio();
    mockStudio.mockReturnValue(state);
    const view = render(<RightTabbedPane />);
    await findDiff();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select notes.md" }));
    mockStudio.mockReturnValue({ ...state, folderId: "other" });
    view.rerender(<RightTabbedPane />);
    expect(screen.getByRole("checkbox", { name: "Select notes.md", checked: false })).toBeTruthy();
  });

  it("preserves an overlong line comment and counts its full path:line prefix at the submission boundary", async () => {
    const state = studio();
    mockStudio.mockReturnValue(state);
    render(<RightTabbedPane />);
    await findDiff();
    fireEvent.click(screen.getByRole("button", { name: "src/view.ts:130 · after · new tail" }));
    const prefix = "src/view.ts:130 — ";
    const max = "a".repeat(20000 - prefix.length);
    const input = screen.getByRole("textbox", { name: "Comment on src/view.ts:130" }) as HTMLTextAreaElement;
    const submit = screen.getByRole("button", { name: "Add comment" }) as HTMLButtonElement;
    fireEvent.change(input, { target: { value: `${max}!` } });
    expect(submit.disabled).toBe(true);
    expect(screen.getByRole("status").textContent).toMatch(/20,000/);
    fireEvent.submit(input.form!);
    expect(input.value).toBe(`${max}!`);
    expect(state.submit).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: max } });
    fireEvent.click(submit);
    expect(state.submit).toHaveBeenCalledExactlyOnceWith(prefix + max);
  });

  it("sends only currently selected applicable paths for external confirmation, never a conflict or an empty array", async () => {
    const state = studio();
    mockStudio.mockReturnValue(state);
    const view = render(<RightTabbedPane />);
    await findDiff();
    const apply = () => screen.getByRole("button", { name: /Apply selected/ }) as HTMLButtonElement;
    expect(apply().disabled).toBe(true);
    expect((screen.getByRole("checkbox", { name: "Select locked.txt" }) as HTMLInputElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("checkbox", { name: "Select src/view.ts" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Select notes.md" }));
    mockStudio.mockReturnValue({ ...state, diffs: [{ ...diffs[0], status: "conflict" }, diffs[1], diffs[2]] });
    view.rerender(<RightTabbedPane />);
    fireEvent.click(apply());
    expect(state.requestApply).toHaveBeenCalledExactlyOnceWith(["notes.md"]);
    fireEvent.click(screen.getByRole("checkbox", { name: "Select notes.md" }));
    fireEvent.click(apply());
    expect(state.requestApply).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: /Rollback/ }));
    expect(state.requestRollback).toHaveBeenCalledOnce();
  });

  it("imports a local patch, refuses files over 2 MiB, and keeps patch and native preview read-only", async () => {
    const state = studio();
    mockStudio.mockReturnValue({ ...state, diffOrigin: "patch" });
    const view = render(<RightTabbedPane />);
    await findDiff();
    const input = screen.getByLabelText("Open a local .patch or .diff file");
    const choose = (file: File) => fireEvent.change(input, { target: { files: [file] } });
    choose(new File([new Uint8Array(2 * 1024 * 1024 + 1)], "large.diff"));
    expect(screen.getByRole("alert").textContent).toMatch(/2 MiB/);
    choose(new File([patch], "renamed.txt"));
    expect(screen.getByRole("alert").textContent).toMatch(/\.patch.*\.diff/);
    expect(state.importPatch).not.toHaveBeenCalled();
    choose(new File([patch], "example.diff"));
    await vi.waitFor(() => expect(state.importPatch).toHaveBeenCalledExactlyOnceWith(patch, "example.diff"));
    expect((screen.getByRole("checkbox", { name: "Select src/view.ts" }) as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /Apply selected/ }) as HTMLButtonElement).disabled).toBe(true);
    for (const [origin, label] of [["preview", /Preview candidates/], ["example", /Example snapshot/]] as const) {
      mockStudio.mockReturnValue({ ...state, diffOrigin: origin });
      view.rerender(<RightTabbedPane />);
      expect(screen.getByText(label)).toBeTruthy();
      expect((screen.getByRole("checkbox", { name: "Select src/view.ts" }) as HTMLInputElement).disabled).toBe(origin !== "example");
    }
  });

  it("replays the local message sequence in array order and hides later graph nodes, rows and details", () => {
    mockStudio.mockReturnValue(studio("swarm"));
    render(<RightTabbedPane />);
    expect(screen.getByText(/Local thread snapshot/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Hive Graph" }));
    const list = () => within(screen.getByRole("list", { name: "Thread timeline" }));
    const graph = () => within(screen.getByRole("group", { name: "Timeline graph" }));
    expect(list().getAllByRole("listitem").map(row => row.textContent)).toEqual([
      expect.stringContaining("Review spacing"), expect.stringContaining("Read local styles"), expect.stringContaining("Layout reviewed"),
    ]);
    expect(graph().getByRole("button", { name: /#2 · Layout/ })).toBeTruthy();
    fireEvent.click(graph().getByRole("button", { name: /#3/ }));
    const slider = screen.getByRole("slider", { name: "Replay position" });
    fireEvent.change(slider, { target: { value: "1" } });
    expect(graph().getAllByRole("button")).toHaveLength(1);
    expect(list().getAllByRole("listitem")).toHaveLength(1);
    expect(screen.queryByText(/Layout reviewed/)).toBeNull();
    fireEvent.change(slider, { target: { value: "2" } });
    expect(list().getByText("Read local styles")).toBeTruthy();
    expect(graph().queryByRole("button", { name: /#3/ })).toBeNull();
  });

  it("shows only explicitly attributed agent messages and submits a note to the local thread", () => {
    const state = studio("agent:Layout");
    mockStudio.mockReturnValue(state);
    render(<RightTabbedPane />);
    expect(screen.getByText("Read local styles")).toBeTruthy();
    expect(screen.queryByText("Review spacing")).toBeNull();
    expect(screen.queryByText("Layout reviewed")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Thought" }));
    expect(screen.queryByText("Read local styles")).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "Local thread note" }), { target: { value: "Check narrow panels" } });
    fireEvent.click(screen.getByRole("button", { name: "Add note" }));
    expect(state.submit).toHaveBeenCalledExactlyOnceWith("Layout — Check narrow panels");
    expect(state.stop).not.toHaveBeenCalled();
  });

  it("preserves a filtered participant note and localizes its length error without translating the name", () => {
    const state = studio("agent:Layout");
    mockStudio.mockReturnValue(state);
    render(<SwitchableInspector />);
    fireEvent.click(screen.getByRole("button", { name: "Thought" }));
    const draft = "а".repeat(20000);
    const input = screen.getByRole("textbox", { name: "Local thread note" }) as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: draft } });
    fireEvent.click(screen.getByRole("button", { name: "Русский" }));
    expect(screen.getByRole("tab", { name: "Layout", selected: true }).title).toBe("Layout");
    expect(screen.getByRole("button", { name: "Размышления", pressed: true })).toBeTruthy();
    expect(screen.getByRole("status").textContent).toMatch(/20\s000 символов/);
    expect((screen.getByRole("button", { name: "Добавить заметку" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.submit(input.form!);
    expect((screen.getByRole("textbox", { name: "Заметка в локальный тред" }) as HTMLTextAreaElement).value).toBe(draft);
    expect(state.submit).not.toHaveBeenCalled();
  });

  it("covers localized empty thread, absent participant, empty timeline and replay-start boundaries", () => {
    const state = studio("plan");
    mockStudio.mockReturnValue({ ...state, thread: null });
    const view = render(<SwitchableInspector />);
    expect(screen.getByText("No thread selected")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Русский" }));
    expect(screen.getByText("Тред не выбран")).toBeTruthy();
    mockStudio.mockReturnValue({ ...state, tab: "agent:Layout", thread: { ...thread, agents: [] } });
    view.rerender(<SwitchableInspector />);
    expect(screen.getByText("Этого участника нет в треде.")).toBeTruthy();
    mockStudio.mockReturnValue({ ...state, tab: "swarm", thread: { ...thread, messages: [] } });
    view.rerender(<SwitchableInspector />);
    fireEvent.click(screen.getByRole("button", { name: "Граф роя" }));
    expect(screen.getByText("В треде ещё нет сообщений.")).toBeTruthy();
    expect((screen.getByRole("slider") as HTMLInputElement).disabled).toBe(true);
    mockStudio.mockReturnValue({ ...state, tab: "swarm" });
    view.rerender(<SwitchableInspector />);
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0" } });
    expect(screen.getByText(/Начало хронологии/)).toBeTruthy();
    expect((screen.getByRole("button", { name: "Предыдущее событие" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("shows all five Kanban columns and maps only agents present in the local snapshot", () => {
    mockStudio.mockReturnValue(studio("swarm"));
    render(<RightTabbedPane />);
    fireEvent.click(screen.getByRole("button", { name: "Kanban" }));
    for (const name of ["Queued", "Working", "Waiting", "Review", "Done"]) expect(screen.getByRole("heading", { name })).toBeTruthy();
    expect(within(screen.getByRole("region", { name: "Waiting" })).getByText("Docs")).toBeTruthy();
    expect(within(screen.getByRole("region", { name: "Done" })).getByText("Layout")).toBeTruthy();
  });

  it("derives Nodes diagnostics solely from the supplied snapshot without printing operation names or CLI paths", () => {
    const state = studio("nodes");
    mockStudio.mockReturnValue({ ...state, info: { version: "1.2.3", platform: "linux", profile: "missing", cli: "/private/cli", operations: ["private.action"] } });
    const view = render(<RightTabbedPane />);
    expect(screen.getByText("1.2.3")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Local diagnostics" }));
    expect(screen.getByRole("status").textContent).toMatch(/profile is not configured/);
    expect(view.container.textContent).not.toMatch(/private/);
    mockStudio.mockReturnValue(state);
    view.rerender(<RightTabbedPane />);
    expect(screen.getByRole("status").textContent).toMatch(/No app.info snapshot/);
    expect(state.stop).not.toHaveBeenCalled();
  });
});
