// @vitest-environment jsdom
import type { ReactNode } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import ConversationPane from "../../src/renderer/shell/ConversationPane";
import { StudioProvider, useStudio } from "../../src/renderer/studio";

afterEach(() => { cleanup(); localStorage.clear(); });

function SwitchLanguage() {
  const { setLanguage } = useI18n();
  return <button onClick={() => setLanguage("ru")}>RU</button>;
}
function start(extra?: ReactNode) {
  render(<LanguageProvider><StudioProvider>{extra}<SwitchLanguage /><ConversationPane /></StudioProvider></LanguageProvider>);
  const input = screen.getByRole("textbox", { name: "Message" });
  fireEvent.change(input, { target: { value: "First note" } });
  fireEvent.keyDown(input, { key: "Enter" });
  return screen.getByRole("region", { name: "Chat transcript" });
}

// These tests cover semantics and state, not scroll layout (see e2e/chat-scroll.spec.ts).
function leaveLatest(viewport: HTMLElement) {
  Object.defineProperties(viewport, { scrollHeight: { value: 1000 }, clientHeight: { value: 300 } });
  viewport.scrollTop = 300;
  fireEvent.scroll(viewport);
}

it("offers a focusable, named transcript and a localized jump outside its live log", () => {
  const viewport = start();
  expect(viewport.tabIndex).toBe(0);
  expect(screen.queryByRole("button", { name: "Jump to latest" })).toBeNull();
  leaveLatest(viewport);
  const jump = screen.getByRole("button", { name: "Jump to latest" });
  expect(jump.tabIndex).toBe(0);
  expect(document.getElementById(jump.getAttribute("aria-controls")!)).toBe(viewport);
  expect(screen.getByRole("log").contains(jump)).toBe(false);
  jump.focus();
  fireEvent.click(screen.getByText("RU"));
  expect(screen.getByRole("button", { name: "К последним" })).toBe(jump);
  expect(document.activeElement).toBe(jump);
  fireEvent.click(jump);
  expect(screen.queryByRole("button", { name: "К последним" })).toBeNull();
  expect(document.activeElement).toBe(viewport);
});

it("a local send resumes follow even when its user row is batched with an activity row", () => {
  const viewport = start();
  leaveLatest(viewport);
  const input = screen.getByRole("textbox", { name: "Message" });
  fireEvent.change(input, { target: { value: "My follow-up" } });
  expect(screen.getByRole("button", { name: "Jump to latest" })).toBeTruthy(); // editing alone is not a send
  fireEvent.keyDown(input, { key: "Enter" });
  expect(screen.getByRole("log").textContent).toContain("My follow-up");
  expect(screen.queryByRole("button", { name: "Jump to latest" })).toBeNull();
  expect(document.activeElement).toBe(input);
});

it("counts each imported metadata-only file without inventing line changes", () => {
  const rename = "diff --git a/old.md b/new.md\nsimilarity index 100%\nrename from old.md\nrename to new.md\n";
  const copy = "diff --git a/guide.md b/notes.md\nsimilarity index 100%\ncopy from guide.md\ncopy to notes.md\n";
  const mode = "diff --git a/task.sh b/task.sh\nold mode 100644\nnew mode 100755\n";
  function Import() {
    const { importPatch } = useStudio();
    return <><button onClick={() => importPatch(rename, "rename.patch")}>Rename only</button>
      <button onClick={() => importPatch(rename + copy + mode, "metadata.patch")}>All metadata</button></>;
  }
  start(<Import />);
  for (const [action, label] of [["Rename only", "1 file changed"], ["All metadata", "3 files changed"]]) {
    fireEvent.click(screen.getByRole("button", { name: action }));
    // Exact button name also rules out invented +0 / −0.
    expect(screen.getByRole("button", { name: label })).toBeTruthy();
  }
});
