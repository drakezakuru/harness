// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import * as studio from "../../src/renderer/studio";
import StudioDiffViewer from "../../src/renderer/components/StudioDiffViewer";

const first = "src/File-0.ts", far = "docs/Target-Ёж.md", oldPath = "Archive/СТАРОЕ.md";
const patch = "@@ -1 +1 @@\n-old\n+new\n";
const rows = (n: number): studio.DiffEntry[] => Array.from({length:n}, (_, i) => ({path:`src/File-${i}.ts`, status:"modified", unified_diff:patch}));
const click = (name: string | RegExp) => fireEvent.click(screen.getByRole("button", {name}));
const filter = () => screen.getByRole<HTMLInputElement>("searchbox");
const search = (value: string) => fireEvent.change(filter(), {target:{value}});
const apply = () => screen.getByRole<HTMLButtonElement>("button", {name:/^(Apply selected|Применить выбранное)/});
const check = (path: string) => screen.getByRole<HTMLInputElement>("checkbox", {name:`Select ${path}`});
function LanguageSwitch() {
  const {language, setLanguage} = useI18n();
  return <button onClick={() => setLanguage(language === "en" ? "ru" : "en")}>Language</button>;
}
function fixture(entries: studio.DiffEntry[], diffOrigin: studio.DiffOrigin = "staging") {
  const state = {diffOrigin, stagingId:"stage", thread:{id:"local"}, folderId:"folder", requestApply:vi.fn()};
  const mock = vi.spyOn(studio, "useStudio");
  const update = (diffs: studio.DiffEntry[]) => mock.mockReturnValue({...state, diffs} as unknown as ReturnType<typeof studio.useStudio>);
  update(entries);
  const content = (shown = true) => <LanguageProvider><LanguageSwitch />{shown && <StudioDiffViewer />}</LanguageProvider>;
  const view = render(content());
  return {...state, update(diffs: studio.DiffEntry[]) { update(diffs); view.rerender(content()); }, mount(shown: boolean) {view.rerender(content(shown));}};
}
beforeEach(() => localStorage.clear());
afterEach(cleanup);

it("starts at 33 files, searches both paths without case or language dependence, announces counts and clears an empty result", () => {
  const initial = rows(32), moved = {path:far, previousPath:oldPath, status:"renamed"};
  const h = fixture(initial,"patch"); expect(screen.queryByRole("searchbox")).toBeNull();
  h.update([...initial, moved]);
  expect(screen.getByRole("searchbox", {name:"Filter by path"})).toBe(filter());
  expect(screen.getByRole("status").textContent).toBe("Files: 33 of 33");
  for (const q of ["archive/старое", "TARGET-ЁЖ"]) {
    search(q); expect(screen.getAllByRole("article")).toHaveLength(1);
    expect(screen.getByText(far)).toBeTruthy(); expect(check(far).disabled).toBe(true);
    expect(screen.getByRole("status").textContent).toBe("Files: 1 of 33");
  }
  click("Language"); expect(screen.getByRole("searchbox", {name:"Фильтр по пути"})).toBe(filter());
  expect(filter().value).toBe("TARGET-ЁЖ"); expect(screen.getByRole("status").textContent).toBe("Файлы: 1 из 33");
  search("old"); // Present in patch content, not in any path.
  expect(screen.queryAllByRole("article")).toHaveLength(0);
  search("нет-[*]-regex"); expect(screen.queryAllByRole("article")).toHaveLength(0);
  expect(screen.getByText("Нет совпадающих путей.")).toBeTruthy(); expect(screen.getByRole("status").textContent).toBe("Файлы: 0 из 33");
  click("Очистить фильтр"); expect(filter().value).toBe(""); expect(document.activeElement).toBe(filter());
  expect(screen.getAllByRole("article")).toHaveLength(32); expect(apply().disabled).toBe(true);
});

it("pages only through matches; a new broad query starts at its first page", () => {
  fixture([...rows(70), {path:far, status:"modified"}]);
  click(/Show more files/); search("src/");
  expect(check(first)).toBeTruthy(); expect(screen.queryByRole("button", {name:/Previous files/})).toBeNull();
  expect(screen.getAllByRole("article")).toHaveLength(32);
  click(/Show more files.*1–32 \/ 70/); click(/Show more files.*33–64 \/ 70/);
  expect(screen.getAllByRole("article")).toHaveLength(6); expect(screen.queryByRole("button", {name:/Show more files/})).toBeNull();
  expect(screen.queryByRole("checkbox", {name:`Select ${far}`})).toBeNull();
  search("file-"); expect(check(first)).toBeTruthy();
});

it("blocks Apply when the filter hides a selection and never revives a conflict or duplicate", () => {
  const entries = [...rows(65), {path:far, status:"modified", unified_diff:patch}];
  const h = fixture(entries);
  fireEvent.click(check(first)); search("target"); fireEvent.click(check(far));
  expect(apply().textContent).toContain("2"); expect(apply().disabled).toBe(true);
  expect(screen.getByText(/Clear the filter to apply\. Hidden selections: 1/)).toBeTruthy();
  fireEvent.click(apply()); expect(h.requestApply).not.toHaveBeenCalled();
  click("Clear filter"); fireEvent.click(apply()); expect(h.requestApply).toHaveBeenCalledExactlyOnceWith([first, far]);
  search("target"); h.update(entries.map(e => e.path === first ? {...e,status:"conflict"} : e));
  fireEvent.click(apply()); expect(h.requestApply).toHaveBeenLastCalledWith([far]);
  h.update([...entries, {path:far, status:"modified"}]); expect(apply().disabled).toBe(true);
  h.update(entries); expect(check(far).checked).toBe(false); expect(apply().disabled).toBe(true);
  fireEvent.click(check(far)); h.mount(false); h.mount(true);
  search("target"); expect(check(far).checked).toBe(false); expect(apply().disabled).toBe(true);
});

function Shell({text}: {text:string}) {
  const s = studio.useStudio();
  return <><button onClick={() => s.importPatch(text,"find.diff")}>Import</button><button onClick={s.hidePane}>Hide</button>
    <button onClick={() => s.openTab("diff")}>Reopen</button>{s.tab === "diff" && <StudioDiffViewer />}</>;
}
it("reveals a distant file directly, keeps the search focused and restores only that path's draft after filtering and unmount", () => {
  const entries = [...rows(69), {path:far, status:"modified", unified_diff:patch}];
  const text = entries.map(e => `--- a/${e.path}\n+++ b/${e.path}\n${patch}`).join("");
  render(<LanguageProvider><studio.StudioProvider><Shell text={text} /></studio.StudioProvider></LanguageProvider>); click("Import");
  click(/Show more files/); search("target"); expect(screen.getAllByRole("article")).toHaveLength(1);
  const open = (path: string) => {
    const btn = screen.getByRole("button", {name:path}); if (btn.getAttribute("aria-expanded") !== "true") fireEvent.click(btn);
    click(`${path}:1 · after · new`);
    return screen.getByRole<HTMLTextAreaElement>("textbox", {name:`Comment on ${path}:1`});
  };
  fireEvent.change(open(far), {target:{value:"distant draft"}});
  search("File-0.ts"); expect(open(first).value).toBe("");
  fireEvent.change(open(first), {target:{value:"first draft"}});
  filter().focus(); search("target");
  expect(screen.getByDisplayValue("distant draft")).toBeTruthy(); expect(document.activeElement).toBe(filter());
  click("Clear filter"); expect(document.activeElement).toBe(filter());
  expect(screen.getAllByRole("article").length).toBeLessThanOrEqual(32);
  click("Hide"); click("Reopen"); expect(filter().value).toBe("");
  expect(screen.getByRole<HTMLTextAreaElement>("textbox", {name:`Comment on ${far}:1`}).value).toBe("distant draft");
  expect(screen.getAllByRole("article").length).toBeLessThanOrEqual(32);
  search("File-0.ts"); expect(screen.getByRole<HTMLTextAreaElement>("textbox", {name:`Comment on ${first}:1`}).value).toBe("first draft");
  expect(apply().disabled).toBe(true);
});
