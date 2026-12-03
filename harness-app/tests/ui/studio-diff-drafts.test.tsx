// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider, useI18n, type Language } from "../../src/renderer/i18n";
import * as studio from "../../src/renderer/studio";
import StudioDiffViewer from "../../src/renderer/components/StudioDiffViewer";
import Composer from "../../src/renderer/shell/Composer";
import App from "../../src/renderer/App";

const path = "src/строка.ts", second = "other/строка.ts";
function patch(file: string) {
  return `--- a/${file}\n+++ b/${file}\n@@ -9,4 +9,5 @@\n same\n-one\n-two\n+first\n+second\n+extra\n end\n`;
}
const en = { split: "Split", unified: "Unified", old: "before", next: "after", comment: "Comment on", cancel: "Cancel comment", send: "Add comment" };
const ru = { split: "Рядом", unified: "Единым списком", old: "до", next: "после", comment: "Комментарий к", cancel: "Отменить комментарий", send: "Добавить комментарий" };
const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const line = (n: number, side: string, text: string, file = path) => `${file}:${n} · ${side} · ${text}`;
const editor = (lang: typeof en, n: number, file = path) => screen.getByRole<HTMLTextAreaElement>("textbox", { name: `${lang.comment} ${file}:${n}` });
const write = (input: HTMLTextAreaElement, text: string) => fireEvent.change(input, { target: { value: text } });

// The controls model the shell's actual mount boundary; no browser, native bridge or file chooser.
function Shell({ text }: { text: string }) {
  const s = studio.useStudio(), { language, setLanguage } = useI18n();
  return <>
    <button onClick={() => s.importPatch(text, "review.patch")}>Import</button>
    <button onClick={s.hidePane}>Hide</button><button onClick={() => s.openTab("diff")}>Reopen</button>
    <button onClick={() => s.openTab("nodes")}>Nodes</button>
    <button onClick={() => setLanguage(language === "en" ? "ru" : "en")}>Language</button>
    {s.tab === "diff" && <StudioDiffViewer />}
    <output aria-label="Posted notes">{s.thread?.messages.filter(m => m.role === "user").map(m => <p key={m.id}>{m.text}</p>)}</output>
  </>;
}
function setup(language: Language = "en", text = patch(path)) {
  render(<LanguageProvider><studio.StudioProvider><Shell text={text} /></studio.StudioProvider></LanguageProvider>);
  click("Import"); if (language === "ru") click("Language");
}
beforeEach(() => localStorage.clear());
afterEach(cleanup);

for (const [language, lang] of [["en", en], ["ru", ru]] as const) {
  describe(`inline diff drafts (${language})`, () => {
    it("maps the active added line Unified → Split → Unified, not the visual row index", () => {
      setup(language);
      const target = line(11, lang.next, "second");
      click(target); write(editor(lang, 11), "  не переводить  ");
      for (const view of [lang.split, lang.unified]) {
        click(view);
        const note = editor(lang, 11);
        expect(note.value).toBe("  не переводить  ");
        const sourceRow = note.form!.previousElementSibling!;
        expect(sourceRow.contains(screen.getByRole("button", { name: target }))).toBe(true);
      }
    });

    it("maps a left context Split → Unified with its old coordinate, even when the new number differs", () => {
      setup(language); click(lang.split);
      click(line(12, lang.old, "end")); write(editor(lang, 12), "old context");
      click(lang.unified);
      expect(editor(lang, 12).value).toBe("old context");
      expect(within(editor(lang, 12).form!).getByText(lang.old)).toBeTruthy();
      click(line(13, lang.next, "end")); expect(editor(lang, 13).value).toBe("");
      write(editor(lang, 13), "new context");
      click(lang.split); expect(editor(lang, 13).value).toBe("new context");
      click(line(12, lang.old, "end")); expect(editor(lang, 12).value).toBe("old context");
    });

    it("keeps two sides of the same number independent; cancel and submit remove only their own draft", () => {
      setup(language); click(lang.split);
      const before = line(9, lang.old, "same"), after = line(9, lang.next, "same");
      click(before); write(editor(lang, 9), "  слева  ");
      click(after); expect(editor(lang, 9).value).toBe(""); write(editor(lang, 9), "right");
      click(line(10, lang.old, "one")); write(editor(lang, 10), "cancel me");
      click(lang.cancel); click(line(10, lang.old, "one")); expect(editor(lang, 10).value).toBe("");
      click(before); expect(editor(lang, 9).value).toBe("  слева  ");
      click(lang.send); // First successful note creates the thread; it must not discard the other side.
      expect(screen.getByLabelText("Posted notes").textContent).toBe(`${path}:9 — слева`);
      click(before); expect(editor(lang, 9).value).toBe("");
      click(after); expect(editor(lang, 9).value).toBe("right");
    });

    it("restores the editor after folding, hiding or switching tabs; identical lines in another file stay separate", () => {
      setup(language, patch(path) + patch(second));
      click(second); click(line(11, lang.next, "second", second)); write(editor(lang, 11, second), "second file");
      click(second); expect(screen.queryByDisplayValue("second file")).toBeNull();
      click(second); expect(editor(lang, 11, second).value).toBe("second file");
      for (const leave of ["Hide", "Nodes"]) {
        click(leave); expect(screen.queryByDisplayValue("second file")).toBeNull();
        click("Reopen"); expect(editor(lang, 11, second).value).toBe("second file");
      }
      click(line(11, lang.next, "second")); expect(editor(lang, 11).value).toBe("");
      click(line(11, lang.next, "second", second)); expect(editor(lang, 11, second).value).toBe("second file");
    });
  });
}

it("keeps a hidden line draft when the composer starts its thread in the same patch", () => {
  render(<LanguageProvider><studio.StudioProvider><Shell text={patch(path)} /><Composer /></studio.StudioProvider></LanguageProvider>);
  click("Import");
  const target = line(10, en.old, "one"), draft = "  clarify this line\nlater  ";
  click(target); write(editor(en, 10), draft); click("Hide");
  write(screen.getByRole("textbox", { name: "Message" }), "Start this review"); click("Send");
  expect(screen.getByLabelText("Posted notes").textContent).toBe("Start this review");
  click("Reopen"); click(target);
  expect(editor(en, 10).value).toBe(draft);
  click(en.send);
  expect(screen.getByLabelText("Posted notes").querySelector("p:last-child")?.textContent).toBe(`${path}:10 — ${draft.trim()}`);
});

it.each([true, false])("keeps the visible preview's fold state and composer focus on the first send (folded: %s)", async folded => {
  render(<App />);
  click("Review changes");
  fireEvent.click(await screen.findByRole("button", { name: "Preview" }));
  const file = "docs/welcome.md", draft = "Finish this comment later";
  const toggle = () => screen.getByRole("button", { name: file });
  click(line(2, en.next, "Open a local review.", file)); write(editor(en, 2, file), draft);
  if (folded) fireEvent.click(toggle());
  const composer = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
  composer.focus(); write(composer, "First message from the composer");
  fireEvent.keyDown(composer, { key: "Enter" });
  expect(screen.getByRole("heading", { name: "First message from the composer" })).toBeTruthy();
  expect.soft(toggle().getAttribute("aria-expanded")).toBe(String(!folded));
  expect(document.activeElement === composer).toBe(true);
  if (folded) {
    expect(screen.queryByDisplayValue(draft)).toBeNull(); fireEvent.click(toggle());
    expect(document.activeElement).toBe(editor(en, 2, file));
  }
  click(en.split); expect(editor(en, 2, file).value).toBe(draft);
  click("Hide inspector"); click("Open right pane");
  expect(editor(en, 2, file).value).toBe(draft); expect(document.activeElement).toBe(editor(en, 2, file));
});

it("never attaches an empty conversation's line draft to an existing thread, even on the same patch", () => {
  function Navigation() {
    const s = studio.useStudio();
    return <><button onClick={s.newThread}>New conversation</button>
      {s.threads.map(thread => <button key={thread.id} onClick={() => s.selectThread(thread.id)}>{thread.title}</button>)}</>;
  }
  render(<LanguageProvider><studio.StudioProvider><Shell text={patch(path)} /><Composer /><Navigation /></studio.StudioProvider></LanguageProvider>);
  write(screen.getByRole("textbox", { name: "Message" }), "Earlier thread"); click("Send");
  click("New conversation"); click("Import");
  const target = line(10, en.old, "one");
  click(target); write(editor(en, 10), "not for the earlier thread"); click("Hide");
  click("Earlier thread"); click("Reopen"); click(target);
  expect(editor(en, 10).value).toBe("");
  expect(screen.getByLabelText("Posted notes").textContent).toBe("Earlier thread");
  click("New conversation"); click(target); expect(editor(en, 10).value).toBe("");
});

it.each(["replacement import", "different project"])("does not attach invalidated line text on first send after a %s", async boundary => {
  function ProjectPicker() {
    const s = studio.useStudio();
    return <><button onClick={() => void s.chooseFolder()}>Choose example project</button>
      {s.folderId && <output aria-label="Selected project">{s.folderName}</output>}</>;
  }
  render(<LanguageProvider><studio.StudioProvider><Shell text={patch(path)} /><Composer /><ProjectPicker /></studio.StudioProvider></LanguageProvider>);
  const target = line(10, en.old, "one");
  click("Import"); click(target); write(editor(en, 10), "belongs to the original review"); click("Hide");
  if (boundary === "different project") {
    click("Choose example project"); expect((await screen.findByLabelText("Selected project")).textContent).toBe("Example project");
  }
  click("Import"); // Same path, coordinates and contents, but not the same review.
  write(screen.getByRole("textbox", { name: "Message" }), "Start the new review"); click("Send");
  click(target); expect(editor(en, 10).value).toBe("");
  expect(screen.getByLabelText("Posted notes").textContent).toBe("Start the new review");
});

it("invalidates a successful reimport even for byte-identical contents; drafts never reach browser storage", () => {
  setup();
  const target = line(10, en.old, "one");
  const persist = vi.spyOn(Storage.prototype, "setItem");
  click(target); write(editor(en, 10), "private note"); click("Hide"); click("Import");
  expect(screen.queryByDisplayValue("private note")).toBeNull();
  click(target); expect(editor(en, 10).value).toBe("");
  write(editor(en, 10), "another note"); click("Import"); click(target); expect(editor(en, 10).value).toBe("");
  expect(persist).not.toHaveBeenCalled();
});

it("restores the source anchor beyond the first page after a paired row moves across the page boundary", () => {
  const size = 65, numbered = (prefix: string) => Array.from({ length: size }, (_, i) => `${prefix}${i + 1}`);
  setup("en", [`--- a/${path}`, `+++ b/${path}`, `@@ -1,${size} +1,${size} @@`, ...numbered("-old "), ...numbered("+new "), ""].join("\n"));
  click(en.split); click(line(65, en.next, "new 65")); write(editor(en, 65), "last pair");
  click(en.unified); expect(editor(en, 65).value).toBe("last pair");
  click(path); click(path); expect(editor(en, 65).value).toBe("last pair");
});

it("keeps source occurrences separate when two native hunks claim the same coordinate; refused submit keeps the text", () => {
  const state = { thread: { id: "thread" }, folderId: "folder", stagingId: "snapshot", diffOrigin: "staging", submit: vi.fn(),
    diffs: [{ path, status: "modified", unified_diff: "@@ -5 +5 @@\n-left 1\n+right 1\n@@ -5 +5 @@\n-left 2\n+right 2\n" }] };
  vi.spyOn(studio, "useStudio").mockReturnValue(state as unknown as ReturnType<typeof studio.useStudio>);
  render(<StudioDiffViewer />);
  click(line(5, en.old, "left 1")); write(editor(en, 5), "first position");
  click(line(5, en.old, "left 2")); expect(editor(en, 5).value).toBe("");
  write(editor(en, 5), "second position"); click(en.send);
  expect(state.submit).toHaveBeenCalledExactlyOnceWith(`${path}:5 — second position`);
  expect(editor(en, 5).value).toBe("second position");
  click(en.split); click(line(5, en.old, "left 1")); expect(editor(en, 5).value).toBe("first position");
});

it("refuses to assign a draft to duplicate paths and drops their stale texts, but not an adjacent file's", () => {
  const entry = { path, status: "modified", unified_diff: patch(path) };
  const adjacent = { ...entry, path: second, unified_diff: patch(second) };
  const state = { thread: null, folderId: "folder", stagingId: "stage", diffOrigin: "staging", diffs: [entry, adjacent] };
  const mock = vi.spyOn(studio, "useStudio");
  const update = (diffs: typeof state.diffs) => mock.mockReturnValue({ ...state, diffs } as unknown as ReturnType<typeof studio.useStudio>);
  update(state.diffs); const view = render(<StudioDiffViewer />);
  const target = line(10, en.old, "one");
  click(target); write(editor(en, 10), "ambiguous");
  click(second); click(line(11, en.next, "second", second)); write(editor(en, 11, second), "keep adjacent");
  update([entry, adjacent, { ...entry }]); view.rerender(<StudioDiffViewer />);
  expect(screen.queryByDisplayValue("ambiguous")).toBeNull();
  expect(screen.getByRole<HTMLButtonElement>("button", { name: target }).disabled).toBe(true);
  expect(editor(en, 11, second).value).toBe("keep adjacent");
  update([adjacent, entry]); view.rerender(<StudioDiffViewer />);
  click(path); click(target); expect(editor(en, 10).value).toBe("");
  expect(editor(en, 11, second).value).toBe("keep adjacent");
});

it.each(["folderId", "stagingId", "thread", "diffOrigin", "identity", "patch"] as const)("does not expose or resurrect a stale draft after changing %s", boundary => {
  const entry = { path, status: "modified", unified_diff: patch(path), identity: "v1" };
  const original = { thread: { id: "thread" }, folderId: "folder", stagingId: "stage", diffOrigin: "staging", diffs: [entry], submit: vi.fn() };
  // Isolate the viewer from RPC; rerender it with the same visible path, number and source text.
  const mock = vi.spyOn(studio, "useStudio");
  const update = (state: typeof original) => mock.mockReturnValue(state as unknown as ReturnType<typeof studio.useStudio>);
  update(original); const view = render(<StudioDiffViewer />);
  const target = line(10, en.old, "one"); click(target); write(editor(en, 10), "stale");
  const changed = { ...original };
  if (boundary === "patch" || boundary === "identity") changed.diffs = [{ ...entry, ...(boundary === "patch" ? { unified_diff: patch(path).replace("+extra", "+another") } : { identity: "v2" }) }];
  else if (boundary === "thread") changed.thread = { id: "other-thread" };
  else changed[boundary] = boundary === "diffOrigin" ? "patch" : "other";
  update(changed); view.rerender(<StudioDiffViewer />);
  expect(screen.queryByDisplayValue("stale")).toBeNull();
  update(original); view.rerender(<StudioDiffViewer />); click(target);
  expect(editor(en, 10).value).toBe(""); expect(original.submit).not.toHaveBeenCalled();
});
