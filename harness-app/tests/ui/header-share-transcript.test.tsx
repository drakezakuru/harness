// @vitest-environment jsdom
// Header Share regression coverage: ConversationPane's share popover closes in the same click
// that saves the transcript. TranscriptExport must stay mounted so CopyTranscript can render.
// These tests mount the real StudioShell (providers, ConversationPane, Composer) to exercise
// the actual parent menuAction/unmount path, not TranscriptExport in isolation.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import StudioShell from "../../src/renderer/shell/StudioShell";
import { StudioProvider } from "../../src/renderer/studio";
import type { DesktopApiLike } from "../../src/renderer/api/client";
import { saveNote } from "./composerNote";

const noteText = "Header share review";
const labels = {
  en: {
    stop: "Stop",
    share: "Share",
    save: "Save transcript (.txt)",
    dialog: "Current transcript",
    nativeHint: "File downloads are available in the browser. In this window, copy the transcript and paste it into a .txt file.",
    fallbackHint: "The download could not start. Copy the transcript and paste it into a text file.",
    copy: "Copy transcript",
    selectManual: "Select text manually",
    copied: "Copied.",
    clipboardUnavailable: "Clipboard unavailable. Copy the selected text manually.",
    manualHint: "Copy the selected text manually.",
    textarea: "Transcript text",
    close: "Close",
  },
  ru: {
    stop: "Остановить",
    share: "Поделиться",
    save: "Сохранить переписку (.txt)",
    dialog: "Текущая переписка",
    nativeHint: "Файлы можно скачать в браузере. В этом окне скопируйте переписку и вставьте её в файл .txt.",
    fallbackHint: "Не удалось начать загрузку. Скопируйте переписку и вставьте её в текстовый файл.",
    copy: "Скопировать переписку",
    selectManual: "Выделить текст вручную",
    copied: "Скопировано.",
    clipboardUnavailable: "Буфер обмена недоступен. Скопируйте выделенный текст вручную.",
    manualHint: "Скопируйте выделенный текст вручную.",
    textarea: "Текст переписки",
    close: "Закрыть",
  },
} as const;

function expectedTranscript(language: "en" | "ru", note = noteText) {
  return language === "ru"
    ? [
        `Переписка: ${note}`,
        `Вы:\n${note}`,
        "Действие (Studio):\nЗапись добавлена в локальный диалог.",
        "Действие (Studio):\nЛокальный пример остановлен.",
      ].join("\n\n") + "\n"
    : [
        `Transcript: ${note}`,
        `You:\n${note}`,
        "Activity (Studio):\nNote added to this thread.",
        "Activity (Studio):\nLocal example stopped.",
      ].join("\n\n") + "\n";
}

function nativeBridge() {
  const rpc = vi.fn<DesktopApiLike["rpc"]>(async (request) => {
    if (request.type === "folder.list") return { ok: true, data: [{ id: "00000000-0000-4000-8000-000000000001", name: "Header workspace" }] };
    if (request.type === "app.info") return { ok: true, data: { version: "test", platform: "linux", profile: "missing", operations: [] } };
    throw new Error(`Unexpected native request: ${request.type}`);
  });
  return { rpc, onEvent: () => () => {} };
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

function read(blob: Blob) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(blob);
  });
}

function setup(desktop?: DesktopApiLike, language: "en" | "ru" = "en") {
  if (language === "ru") localStorage.setItem("harness.studio.language.v1", "ru");
  return render(<LanguageProvider><StudioProvider desktop={desktop}><StudioShell /></StudioProvider></LanguageProvider>);
}

async function waitForFolder() {
  await screen.findByRole("button", { name: "Header workspace" });
}

function seedThread(language: "en" | "ru", note = noteText) {
  saveNote(note);
  fireEvent.click(screen.getByRole("button", { name: labels[language].stop }));
}

function openHeaderShare(language: "en" | "ru") {
  const share = screen.getByRole<HTMLButtonElement>("button", { name: labels[language].share });
  fireEvent.click(share);
  const menu = screen.getByRole("menu", { name: labels[language].share });
  return { share, menu };
}

function saveFromHeader(language: "en" | "ru") {
  const { share, menu } = openHeaderShare(language);
  fireEvent.click(within(menu).getByRole("button", { name: labels[language].save }));
  return share;
}

function newThreadShortcut() {
  fireEvent.keyDown(window, { key: "n", code: "KeyN", ctrlKey: true });
}

beforeEach(() => { localStorage.clear(); sessionStorage.clear(); });
afterEach(() => {
  cleanup();
  localStorage.clear();
  sessionStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it.each(["en", "ru"] as const)("opens the native header Share transcript dialog and copies the current thread (%s)", async language => {
  const ui = labels[language];
  const bridge = nativeBridge();
  const { create, click } = browserDownload();
  const write = vi.fn<(value: string) => Promise<void>>().mockResolvedValue(undefined);
  clipboard(write);
  setup(bridge, language);
  await waitForFolder();
  seedThread(language);

  const share = screen.getByRole<HTMLButtonElement>("button", { name: ui.share });
  expect(share.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(share);
  const menu = screen.getByRole("menu", { name: ui.share });
  expect(share.getAttribute("aria-expanded")).toBe("true");
  expect(share.closest(".hc-popover-anchor")?.contains(menu)).toBe(true);
  expect(write).not.toHaveBeenCalled();
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();

  fireEvent.click(within(menu).getByRole("button", { name: ui.save }));
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();
  expect(share.getAttribute("aria-expanded")).toBe("false");
  const dialogEl = screen.getByRole("dialog", { name: ui.dialog });
  expect(dialogEl.tagName).toBe("DIALOG");
  expect(dialogEl.parentElement).toBe(document.body);
  expect(within(dialogEl).getByText(ui.nativeHint)).toBeTruthy();
  expect(within(dialogEl).queryByText(ui.fallbackHint)).toBeNull();
  const copyButton = within(dialogEl).getByRole("button", { name: ui.copy });
  expect(write).not.toHaveBeenCalled();
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();

  // Pointer events inside the portaled modal belong to the dialog, not to the closed share anchor.
  fireEvent.pointerDown(copyButton);
  expect(dialogEl.isConnected).toBe(true);
  fireEvent.click(copyButton);
  await waitFor(() => expect(write).toHaveBeenCalledExactlyOnceWith(expectedTranscript(language)));
  expect(await within(dialogEl).findByText(ui.copied)).toBeTruthy();
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();
  expect(bridge.rpc.mock.calls.map(([request]) => request.type).sort()).toEqual(["app.info", "folder.list"]);
});

it.each(["en", "ru"] as const)("mounts the header Share download-fallback dialog without implicit clipboard writes (%s)", async language => {
  const ui = labels[language];
  const { create, click } = browserDownload();
  create.mockImplementation(() => { throw new Error("no blob downloads"); });
  const write = vi.fn<(value: string) => Promise<void>>().mockResolvedValue(undefined);
  clipboard(write);
  setup(undefined, language);
  seedThread(language);

  saveFromHeader(language);
  const dialogEl = screen.getByRole("dialog", { name: ui.dialog });
  const dialog = within(dialogEl);
  expect(dialog.getByText(ui.fallbackHint)).toBeTruthy();
  expect(dialog.queryByText(ui.nativeHint)).toBeNull();
  expect(dialog.getByRole("button", { name: ui.copy })).toBeTruthy();
  expect(create).toHaveBeenCalledOnce();
  expect(click).not.toHaveBeenCalled();
  expect(write).not.toHaveBeenCalled();
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();
  expect(document.querySelector("a[download]")).toBeNull();
});

it("downloads from header Share, closes the menu and restores focus to the Share button", async () => {
  const ui = labels.en;
  const { create, revoke, click } = browserDownload();
  const write = vi.fn<(value: string) => Promise<void>>().mockResolvedValue(undefined);
  clipboard(write);
  setup();
  seedThread("en");

  const share = screen.getByRole<HTMLButtonElement>("button", { name: ui.share });
  fireEvent.click(share);
  const menu = screen.getByRole("menu", { name: ui.share });
  const save = within(menu).getByRole("button", { name: ui.save });
  save.focus();
  expect(document.activeElement).toBe(save);

  let blob: Blob | undefined;
  vi.useFakeTimers();
  try {
    fireEvent.click(save);
    expect(create).toHaveBeenCalledOnce();
    expect(click).toHaveBeenCalledExactlyOnceWith("transcript-Header-share-review.txt");
    expect(revoke).not.toHaveBeenCalled();
    blob = create.mock.calls[0]![0];
    expect(blob.type).toBe("text/plain;charset=utf-8");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();
    expect(share.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(share);
    expect(write).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1000);
    expect(revoke).toHaveBeenCalledExactlyOnceWith("blob:unit-test");
  } finally {
    vi.useRealTimers();
  }
  expect(blob).toBeTruthy();
  expect(await read(blob!)).toBe(expectedTranscript("en"));
});

it("closes header Share on Escape or outside pointerdown without leaking focus or listeners", () => {
  const ui = labels.en;
  const { create, click } = browserDownload();
  const write = vi.fn<(value: string) => Promise<void>>().mockResolvedValue(undefined);
  clipboard(write);
  setup();
  seedThread("en");

  const share = screen.getByRole<HTMLButtonElement>("button", { name: ui.share });
  fireEvent.click(share);
  const menu = screen.getByRole("menu", { name: ui.share });
  const save = within(menu).getByRole("button", { name: ui.save });
  save.focus();
  fireEvent.keyDown(save, { key: "Escape" });
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();
  expect(share.getAttribute("aria-expanded")).toBe("false");
  expect(document.activeElement).toBe(share);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();
  expect(write).not.toHaveBeenCalled();

  fireEvent.click(share);
  expect(screen.getByRole("menu", { name: ui.share })).toBeTruthy();
  fireEvent.pointerDown(screen.getByRole("heading", { name: noteText }));
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();
  expect(share.getAttribute("aria-expanded")).toBe("false");
  expect(document.activeElement).toBe(share);
  expect(screen.queryByRole("dialog")).toBeNull();

  // Closed share listeners are gone: later pointer/Escape events must not steal focus back.
  const message = screen.getByRole("textbox", { name: "Message" });
  message.focus();
  fireEvent.pointerDown(document.body);
  expect(document.activeElement).toBe(message);
  fireEvent.keyDown(message, { key: "Escape" });
  expect(document.activeElement).toBe(message);
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();
  expect(write).not.toHaveBeenCalled();
});

it.each([["missing", "en"], ["denied", "ru"]] as const)("keeps the header transcript dialog manual with a %s clipboard (%s)", async (reason, language) => {
  const ui = labels[language];
  const bridge = nativeBridge();
  const { create, click } = browserDownload();
  const write = vi.fn<(value: string) => Promise<void>>(async () => {
    if (reason === "denied") throw new Error("private clipboard error");
  });
  clipboard(reason === "denied" ? write : undefined);
  setup(bridge, language);
  await waitForFolder();
  seedThread(language);

  const share = saveFromHeader(language);
  const dialogEl = screen.getByRole("dialog", { name: ui.dialog });
  const dialog = within(dialogEl);
  expect(write).not.toHaveBeenCalled();
  expect(dialog.queryByRole("textbox", { name: ui.textarea })).toBeNull();
  fireEvent.click(dialog.getByRole("button", { name: ui.copy }));
  expect(await dialog.findByText(ui.clipboardUnavailable)).toBeTruthy();
  expect(dialogEl.textContent).not.toContain("private clipboard error");
  if (reason === "denied") expect(write).toHaveBeenCalledExactlyOnceWith(expectedTranscript(language));
  else expect(write).not.toHaveBeenCalled();
  const box = dialog.getByRole<HTMLTextAreaElement>("textbox", { name: ui.textarea });
  expect(box.value).toBe(expectedTranscript(language));
  expect(box.readOnly).toBe(true);
  expect(document.activeElement).toBe(box);
  expect([box.selectionStart, box.selectionEnd]).toEqual([0, box.value.length]);
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();

  fireEvent.click(dialog.getByRole("button", { name: ui.close }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(share);
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();

  // Reopening starts fresh: the previous snapshot and manual textarea do not leak.
  fireEvent.click(share);
  expect(screen.getByRole("menu", { name: ui.share })).toBeTruthy();
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.keyDown(share, { key: "Escape" });
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();
  expect(bridge.rpc.mock.calls.map(([request]) => request.type).sort()).toEqual(["app.info", "folder.list"]);
});

it("selects the header transcript manually without touching the clipboard", async () => {
  const ui = labels.en;
  const bridge = nativeBridge();
  const { create, click } = browserDownload();
  clipboard(undefined);
  setup(bridge, "en");
  await waitForFolder();
  seedThread("en");

  const share = saveFromHeader("en");
  const dialog = within(screen.getByRole("dialog", { name: ui.dialog }));
  expect(dialog.queryByText(ui.clipboardUnavailable)).toBeNull();
  fireEvent.click(dialog.getByRole("button", { name: ui.selectManual }));
  expect(dialog.getByText(ui.manualHint)).toBeTruthy();
  expect(dialog.queryByText(ui.clipboardUnavailable)).toBeNull();
  expect(dialog.queryByRole("button", { name: ui.copy })).toBeNull();
  const box = dialog.getByRole<HTMLTextAreaElement>("textbox", { name: ui.textarea });
  expect(box.value).toBe(expectedTranscript("en"));
  expect(box.readOnly).toBe(true);
  expect(document.activeElement).toBe(box);
  expect([box.selectionStart, box.selectionEnd]).toEqual([0, box.value.length]);
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();

  fireEvent.click(dialog.getByRole("button", { name: ui.close }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(share);
  expect(bridge.rpc.mock.calls.map(([request]) => request.type).sort()).toEqual(["app.info", "folder.list"]);
});

it("closes header Share and drops transcript snapshots when the active thread changes", async () => {
  const ui = labels.en;
  const bridge = nativeBridge();
  const write = vi.fn<(value: string) => Promise<void>>().mockResolvedValue(undefined);
  clipboard(write);
  setup(bridge, "en");
  await waitForFolder();

  // Phase 1: an open header Share menu must not stay open across a thread switch.
  seedThread("en", "First header thread");
  fireEvent.click(screen.getByRole("button", { name: ui.share }));
  expect(screen.getByRole("menu", { name: ui.share })).toBeTruthy();
  newThreadShortcut();
  expect(screen.queryByRole("button", { name: ui.share })).toBeNull();
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();

  seedThread("en", "Second header thread");
  const shareB = screen.getByRole<HTMLButtonElement>("button", { name: ui.share });
  expect(shareB.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();

  // Phase 2: switching the thread while the modal dialog is open unmounts the old snapshot/dialog.
  fireEvent.click(shareB);
  fireEvent.click(within(screen.getByRole("menu", { name: ui.share })).getByRole("button", { name: ui.save }));
  expect(within(screen.getByRole("dialog", { name: ui.dialog })).getByRole("button", { name: ui.copy })).toBeTruthy();
  newThreadShortcut();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("button", { name: ui.share })).toBeNull();
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();

  seedThread("en", "Third header thread");
  const shareC = screen.getByRole<HTMLButtonElement>("button", { name: ui.share });
  expect(shareC.getAttribute("aria-expanded")).toBe("false");
  expect(screen.queryByRole("menu", { name: ui.share })).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();

  // Saving from thread C reports only thread C, never an earlier snapshot.
  fireEvent.click(shareC);
  fireEvent.click(within(screen.getByRole("menu", { name: ui.share })).getByRole("button", { name: ui.save }));
  const dialogC = within(screen.getByRole("dialog", { name: ui.dialog }));
  fireEvent.click(dialogC.getByRole("button", { name: ui.copy }));
  await waitFor(() => expect(write).toHaveBeenCalledExactlyOnceWith(expectedTranscript("en", "Third header thread")));
  const copied = write.mock.calls[0]![0];
  expect(copied).toContain("Third header thread");
  expect(copied).not.toContain("First header thread");
  expect(copied).not.toContain("Second header thread");
});
