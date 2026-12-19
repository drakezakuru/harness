// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import Composer from "../../src/renderer/shell/Composer";
import { StudioProvider, useStudio } from "../../src/renderer/studio";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import type { DesktopApiLike } from "../../src/renderer/api/client";
import { transcriptFilename } from "../../src/renderer/studio/transcript";
import { saveNote } from "./composerNote";

const enSave = "Save transcript (.txt)", ruSave = "Сохранить переписку (.txt)";
const text = "Код / code:\n\n```js\n  const 漢 = '<tag>';  \n\treturn 漢;\n```";
const sample = [
  "Transcript: Welcome screen review",
  "You:\nReview the welcome message and the workspace layout.",
  "Explanatory step (Design):\nExample outline: review the copy first, then the interface states.",
  "Activity (Design):\nReviewed lines in docs/welcome.md.",
  "Assistant (Review):\nSuggested prompt: **Open a local diff and leave a comment on a line.** The inspector shows the changes for this example.",
  "Card (Review):\nReview summary\nSample data only. No files were changed.",
].join("\n\n");

function SetupControls() {
  const studio = useStudio(), { setLanguage } = useI18n();
  return <><button onClick={studio.newThread}>New</button><button onClick={studio.goBack}>Back</button>
    <button onClick={() => setLanguage("ru")}>RU</button><Composer /></>;
}
function setup(desktop?: DesktopApiLike) {
  return render(<LanguageProvider><StudioProvider desktop={desktop}><SetupControls /></StudioProvider></LanguageProvider>);
}
function nativeBridge() {
  const rpc = vi.fn<DesktopApiLike["rpc"]>(async request => {
    if (request.type === "folder.list") return { ok: true, data: [{ id: "private-id", name: "private-folder" }] };
    if (request.type === "app.info") return { ok: true, data: { version: "test", profile: "private-profile" } };
    throw new Error("Unexpected native request");
  });
  return { rpc, onEvent: vi.fn() };
}
function browserDownload() {
  const create = vi.fn((_blob: Blob) => "blob:unit-test"), revoke = vi.fn();
  vi.stubGlobal("URL", class extends URL { static override createObjectURL = create; static override revokeObjectURL = revoke; });
  const click = vi.fn<(filename: string) => void>();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) { click(this.download); });
  return { create, revoke, click };
}
function clipboard(writeText?: (value: string) => Promise<void>) {
  vi.stubGlobal("navigator", Object.create(navigator, { clipboard: { value: writeText && { writeText } } }));
}
function menuItem(name: string, menuName = "Local actions") {
  const summary = screen.getByLabelText(menuName);
  fireEvent.click(summary);
  return within(summary.closest("details")!).getByRole("button", { name });
}
function send(value: string) {
  const box = screen.getByRole("textbox", { name: "Message" });
  saveNote(value, box);
}
function read(blob: Blob) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader(); reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error); reader.readAsText(blob);
  });
}

beforeEach(() => localStorage.clear());
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

it("keeps filenames short, single-component and safe for literal device names and Unicode titles", () => {
  for (const title of ["CON", "aux", "COM1.txt", "NUL .", "LPT²", "../\\a:b?.txt", "Cafe\u0301\u202e.exe", "𠮷".repeat(300), "...///"]) {
    const file = transcriptFilename(title);
    expect(file).toMatch(/^transcript(?:-[\p{L}\p{M}\p{N}-]+)?\.txt$/u);
    expect(new TextEncoder().encode(file).length).toBeLessThan(255);
  }
  expect(transcriptFilename("../. /< >")).toBe("transcript.txt");
  expect(transcriptFilename("Cafe\u0301 / 測試")).toBe("transcript-Café-測試.txt");
});

it("has no export before the first submitted message, even with a draft", () => {
  const { create } = browserDownload(); setup();
  fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "unsent" } });
  fireEvent.click(screen.getByLabelText("Local actions"));
  expect(screen.queryByText(enSave)).toBeNull(); expect(create).not.toHaveBeenCalled();
});

it("projects only the current thread, preserves source text and releases the browser download URL", async () => {
  const { create, revoke, click } = browserDownload(); setup();
  send("another thread — should never appear");
  fireEvent.click(screen.getByText("New")); fireEvent.click(menuItem("Open example thread"));
  send(text); fireEvent.click(screen.getByRole("button", { name: "Stop" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Message" }), { target: { value: "private draft" } });
  const store = vi.spyOn(Storage.prototype, "setItem");
  const save = menuItem(enSave);
  expect(create).not.toHaveBeenCalled(); expect(click).not.toHaveBeenCalled();
  vi.useFakeTimers(); fireEvent.click(save);
  expect(create).toHaveBeenCalledOnce(); expect(click).toHaveBeenCalledOnce();
  const blob = create.mock.calls[0]![0];
  expect(blob.type).toBe("text/plain;charset=utf-8");
  expect(click).toHaveBeenCalledExactlyOnceWith("transcript-Welcome-screen-review.txt");
  vi.runAllTimers(); expect(revoke).toHaveBeenCalledExactlyOnceWith("blob:unit-test"); vi.useRealTimers();
  expect(await read(blob)).toBe(`${sample}\n\nYou:\n${text}\n\nActivity (Studio):\nNote added to this thread.\n\nActivity (Studio):\nLocal example stopped.\n`);
  expect(screen.getByLabelText("Local actions").closest("details")?.open).toBe(false);
  expect(document.activeElement).toBe(screen.getByLabelText("Local actions"));
  expect(store).not.toHaveBeenCalled();
});

it("offers explicit native copying in Russian without downloading, persisting or making an export RPC", async () => {
  const bridge = nativeBridge(), { create, click } = browserDownload(), write = vi.fn().mockResolvedValue(undefined);
  clipboard(write); setup(bridge); expect((await screen.findAllByText("private-folder")).length).toBeGreaterThan(0);
  fireEvent.click(menuItem("Open example thread")); send(text);
  fireEvent.click(screen.getByText("RU"));
  const store = vi.spyOn(Storage.prototype, "setItem");
  fireEvent.click(menuItem(ruSave, "Локальные действия"));
  const dialog = within(screen.getByRole("dialog", { name: "Текущая переписка" }));
  expect(dialog.getByText(/в браузере/i)).toBeTruthy(); expect(write).not.toHaveBeenCalled();
  fireEvent.click(dialog.getByRole("button", { name: "Скопировать переписку" }));
  expect(await dialog.findByText("Скопировано.")).toBeTruthy(); expect(write).toHaveBeenCalledOnce();
  const copied = write.mock.calls[0]![0];
  for (const part of ["Переписка: Ревью приветственного экрана", "Вы:", "Описание шага (Design):", "Действие (Design):", "Ассистент (Review):", "Карточка (Review):\nИтог ревью\nДемонстрационные данные, без записи на диск.", text]) expect(copied).toContain(part);
  expect(copied).not.toMatch(/Текст готов к просмотру|Добавить заметку|Проверить контраст|private-|design\/tokens\.css|<p>/);
  expect(create).not.toHaveBeenCalled(); expect(click).not.toHaveBeenCalled(); expect(store).not.toHaveBeenCalled();
  expect(bridge.rpc.mock.calls.map(([r]) => r.type).sort()).toEqual(["app.info", "folder.list"]);
});

it("offers manual selection without permission and ignores duplicate or late clipboard writes", async () => {
  let finish!: () => void;
  const pending = new Promise<void>(resolve => { finish = resolve; });
  const write = vi.fn(() => pending); clipboard(write);
  setup(nativeBridge()); expect((await screen.findAllByText("private-folder")).length).toBeGreaterThan(0);
  fireEvent.click(menuItem("Open example thread"));
  function open() { fireEvent.click(menuItem(enSave)); return within(screen.getByRole("dialog", { name: "Current transcript" })); }
  let dialog = open(); fireEvent.click(dialog.getByRole("button", { name: "Select text manually" }));
  expect(write).not.toHaveBeenCalled();
  expect(dialog.getByRole<HTMLTextAreaElement>("textbox", { name: "Transcript text" }).value).toBe(`${sample}\n`);
  expect(dialog.queryByText(/clipboard unavailable/i)).toBeNull();
  fireEvent.click(dialog.getByRole("button", { name: "Close" }));
  dialog = open(); const copy = dialog.getByRole("button", { name: "Copy transcript" });
  fireEvent.click(copy); fireEvent.click(copy); expect(write).toHaveBeenCalledOnce();
  expect(dialog.getByRole("status").textContent).toMatch(/copying/i);
  fireEvent.click(dialog.getByRole("button", { name: "Select text manually" }));
  const manual = dialog.getByRole<HTMLTextAreaElement>("textbox", { name: "Transcript text" });
  await act(async () => { finish(); await pending; });
  expect(document.activeElement).toBe(manual); expect([manual.selectionStart, manual.selectionEnd]).toEqual([0, manual.value.length]);
  expect(dialog.queryByText("Copied.")).toBeNull();
});

it.each(["missing", "denied"])("allows manual selection with a %s clipboard and returns focus on close", async reason => {
  const bridge = nativeBridge(); browserDownload();
  clipboard(reason === "denied" ? async () => { throw new Error("private error details"); } : undefined);
  setup(bridge); expect((await screen.findAllByText("private-folder")).length).toBeGreaterThan(0);
  fireEvent.click(menuItem("Open example thread")); fireEvent.click(menuItem(enSave));
  const dialog = within(screen.getByRole("dialog", { name: "Current transcript" }));
  fireEvent.click(dialog.getByRole("button", { name: "Copy transcript" }));
  expect(await dialog.findByText(/copy the selected text manually/i)).toBeTruthy();
  const box = dialog.getByRole("textbox", { name: "Transcript text" }) as HTMLTextAreaElement;
  expect(box.value).toBe(`${sample}\n`); expect(box.readOnly).toBe(true);
  expect(document.activeElement).toBe(box); expect([box.selectionStart, box.selectionEnd]).toEqual([0, box.value.length]);
  fireEvent.click(dialog.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("dialog")).toBeNull(); expect(document.activeElement).toBe(screen.getByLabelText("Local actions"));
});

it("offers the same fallback if a browser cannot start a download and never copies implicitly", async () => {
  const { create } = browserDownload(); create.mockImplementation(() => { throw new Error("no blob downloads"); });
  const write = vi.fn().mockResolvedValue(undefined); clipboard(write); setup();
  fireEvent.click(menuItem("Open example thread")); fireEvent.click(menuItem(enSave));
  const dialog = within(screen.getByRole("dialog", { name: "Current transcript" }));
  expect(dialog.getByText(/download could not start/i)).toBeTruthy(); expect(write).not.toHaveBeenCalled();
  fireEvent.click(dialog.getByRole("button", { name: "Copy transcript" }));
  await waitFor(() => expect(write).toHaveBeenCalledExactlyOnceWith(`${sample}\n`));
});
