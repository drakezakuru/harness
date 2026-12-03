// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import * as studio from "../../src/renderer/studio";
import StudioDiffViewer from "../../src/renderer/components/StudioDiffViewer";

const oldPath = "src/старое имя.ts", path = "lib/new name.ts";
const entry = { path, previousPath: oldPath, status: "renamed" };
const patch = "@@ -3,2 +9,2 @@\n common\n-old\n+new\n";
const click = (name: string | RegExp) => fireEvent.click(screen.getByRole("button", {name}));
beforeEach(() => localStorage.clear());
afterEach(cleanup);
function ToggleLanguage() {
  const { language, setLanguage } = useI18n();
  return <button onClick={() => setLanguage(language === "en" ? "ru" : "en")}>Language</button>;
}
function fixture(diffs: studio.DiffEntry[]) {
  const state = { diffs, diffOrigin: "patch", stagingId: "", folderId: "local", thread: {id:"thread"}, submit: vi.fn(() => "thread"), requestApply: vi.fn() };
  const mock = vi.spyOn(studio, "useStudio");
  const show = (rows: studio.DiffEntry[]) => mock.mockReturnValue({...state, diffs: rows} as unknown as ReturnType<typeof studio.useStudio>);
  show(diffs);
  const content = () => <LanguageProvider><ToggleLanguage /><StudioDiffViewer /></LanguageProvider>;
  const view = render(content());
  return {...state, change(rows: studio.DiffEntry[]) { show(rows); view.rerender(content()); }};
}

it("localizes rename, copy and metadata-only rows; no source targets or write actions for hunkless imports", () => {
  const dest = "copy/target.txt", original = "source/original.txt";
  const state = fixture([entry, {path:dest, previousPath:original, status:"copied"}, {path:"mode.sh", status:"metadata"}]);
  for (const ru of [false, true]) {
    if (ru) click("Language");
    const files = screen.getAllByRole("article");
    for (const [i, label, from, to] of [[0, ru ? "Переименован" : "Renamed", oldPath, path], [1, ru ? "Скопирован" : "Copied", original, dest]] as const) {
      const file = within(files[i]!);
      expect(file.getByText(label)).toBeTruthy();
      expect(file.getByText(`${ru ? "Исходный путь" : "Source path"}:`)).toBeTruthy();
      expect(file.getByText(from)).toBeTruthy();
      expect(file.getByText(`${ru ? "Конечный путь" : "Destination path"}:`)).toBeTruthy();
      expect(file.getByText(to)).toBeTruthy();
    }
    expect(within(files[2]!).getByText(ru ? "Метаданные" : "Metadata")).toBeTruthy();
    for (const file of files) {
      expect(within(file).getByText(ru ? "Только метаданные — нет строк для комментирования." : "Metadata only — no lines to comment on.")).toBeTruthy();
      expect(within(file).queryAllByRole("button")).toHaveLength(0);
      expect(within(file).getByRole<HTMLInputElement>("checkbox").disabled).toBe(true);
    }
    expect(screen.getByRole<HTMLButtonElement>("button", {name: ru ? "Применить выбранное · 0" : "Apply selected · 0"}).disabled).toBe(true);
  }
  expect(state.requestApply).not.toHaveBeenCalled(); expect(state.submit).not.toHaveBeenCalled();
});

it("labels hunkless additions and deletions without size, coordinates or write actions, not text hunks", () => {
  fixture([
    {path:"empty.txt", status:"added", unified_diff:"diff --git a/empty.txt b/empty.txt\nnew file mode 100644\n"},
    {path:"gone.txt", status:"deleted", unified_diff:"diff --git a/gone.txt b/gone.txt\ndeleted file mode 100644\n"},
    {path:"text.txt", status:"added", unified_diff:"@@ -0,0 +1 @@\n+first\n"},
  ]);
  click("gone.txt"); click("text.txt");
  const [added, deleted, changed] = screen.getAllByRole("article");
  for (const ru of [false, true]) {
    if (ru) click("Language");
    const label = ru ? "Только метаданные — нет строк для комментирования." : "Metadata only — no lines to comment on.";
    expect(within(added!).getByText(ru ? "Добавлен" : "Added")).toBeTruthy();
    expect(within(deleted!).getByText(ru ? "Удалён" : "Deleted")).toBeTruthy();
    for (const file of [added!, deleted!]) {
      expect(within(file).getByText(label)).toBeTruthy();
      expect(within(file).getByRole<HTMLInputElement>("checkbox").disabled).toBe(true);
      expect(within(file).queryByRole("button", {name: /:\d+/})).toBeNull();
      expect(file.textContent).not.toMatch(/0 bytes|0 байт/i);
    }
    expect(within(changed!).queryByText(label)).toBeNull();
    expect(within(changed!).getByRole("button", {name:/text\.txt:1/})).toBeTruthy();
    expect(screen.getByRole<HTMLButtonElement>("button", {name:ru ? "Применить выбранное · 0" : "Apply selected · 0"}).disabled).toBe(true);
  }
});

it.each(["renamed", "copied"])("uses the source path for old-side notes on a %s file and invalidates a changed source", status => {
  const changed = {...entry, status, unified_diff:patch};
  const state = fixture([changed]); click("Split");
  click(`${oldPath}:3 · before · common`);
  const input = screen.getByRole("textbox", {name:`Comment on ${oldPath}:3`});
  fireEvent.change(input, {target:{value:"old note"}}); click("Unified"); click("Add comment");
  expect(state.submit).toHaveBeenCalledExactlyOnceWith(`${oldPath}:3 — old note`);
  click(`${path}:10 · after · new`); fireEvent.change(screen.getByRole("textbox", {name:`Comment on ${path}:10`}), {target:{value:"new draft"}});
  state.change([{...changed, previousPath:"other/source.ts"}]);
  expect(screen.queryByDisplayValue("new draft")).toBeNull();
  click(`${path}:10 · after · new`); expect(screen.getByRole<HTMLTextAreaElement>("textbox", {name:`Comment on ${path}:10`}).value).toBe("");
});

function WithImportedPatch({text}: {text: string}) {
  const s = studio.useStudio();
  return <><button onClick={() => s.importPatch(text,"pages.diff")}>Import</button><button onClick={s.hidePane}>Hide</button>
    <button onClick={() => s.openTab("diff")}>Reopen</button>{s.tab === "diff" && <StudioDiffViewer />}</>;
}
it("marks real hunkless Git imports as metadata-only even when unified_diff contains extended headers", () => {
  const text = ["diff --git a/old.ts b/new.ts", "similarity index 100%", "rename from old.ts", "rename to new.ts",
    "diff --git a/tool.sh b/tool.sh", "old mode 100644", "new mode 100755", ""].join("\n");
  render(<LanguageProvider><studio.StudioProvider><WithImportedPatch text={text} /></studio.StudioProvider></LanguageProvider>);
  click("Import");
  const files = screen.getAllByRole("article"); expect(files).toHaveLength(2);
  for (const file of files) {
    expect(within(file).getByText("Metadata only — no lines to comment on.")).toBeTruthy();
    expect(file.querySelector(".si-line")).toBeNull();
  }
  click("tool.sh"); expect(screen.getByText("new mode 100755")).toBeTruthy();
  expect(screen.queryByRole("button", {name:/tool\.sh:\d+/})).toBeNull();
  expect(screen.getByRole<HTMLButtonElement>("button", {name:"Apply selected · 0"}).disabled).toBe(true);
});

it("restores a distant editor into at most 120 rows and 32 files, with both directions still reachable", () => {
  const distant = 36, name = (i: number) => `file-${i}.txt`;
  const content = (i: number) => {
    const n = i === distant ? 249 : 1;
    return [`--- a/${name(i)}`, `+++ b/${name(i)}`, `@@ -0,0 +1,${n} @@`, ...Array.from({length:n}, (_, j) => `+line ${j+1}`), ""].join("\n");
  };
  const text = Array.from({length:66}, (_, i) => content(i)).join("");
  const view = render(<LanguageProvider><studio.StudioProvider><WithImportedPatch text={text} /></studio.StudioProvider></LanguageProvider>);
  click("Import"); click(/Show more files/); click(name(distant)); click(/Show more lines/);
  click(`${name(distant)}:153 · after · line 153`);
  fireEvent.change(screen.getByRole("textbox", {name:`Comment on ${name(distant)}:153`}), {target:{value:"far note"}});
  click("Hide"); click("Reopen");
  const rowCount = () => view.container.querySelectorAll(".si-patch .si-line, .si-patch .si-patch-meta").length;
  expect(screen.getByDisplayValue("far note")).toBeTruthy();
  expect(screen.getAllByRole("article").length).toBeLessThanOrEqual(32);
  expect(rowCount()).toBeLessThanOrEqual(120);
  click(/Previous lines/); expect(screen.getByRole("button", {name:`${name(distant)}:1 · after · line 1`})).toBeTruthy();
  click(/Show more lines/); expect(screen.getByDisplayValue("far note")).toBeTruthy();
  click(/Show more lines/); expect(screen.getByRole("button", {name:`${name(distant)}:249 · after · line 249`})).toBeTruthy();
  click(/Previous files/); expect(screen.getByRole("button", {name:name(0)})).toBeTruthy();
  click(/Show more files/); expect(screen.getByDisplayValue("far note")).toBeTruthy();
  click(/Show more files/); expect(screen.getByRole("button", {name:name(65)})).toBeTruthy();
});
