// @vitest-environment jsdom
// Independent regressions for the Composer model popover UX fix:
// keyboard/Escape focus restoration, outside pointerdown/mousedown dismissal that keeps
// the draft and the newly clicked control's focus, Manage models -> Settings handoff,
// and stale blocked notices in real engine mode. Mounts the actual StudioShell /
// StudioProvider / LanguageProvider with local mocked DesktopApiLike fixtures only.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import StudioShell from "../../src/renderer/shell/StudioShell";
import { StudioProvider } from "../../src/renderer/studio";
import type { DesktopApiLike } from "../../src/renderer/api/client";
import type { FolderDto, RpcResponse } from "../../src/shared/ipc";

const LANGUAGE_KEY = "harness.studio.language.v1";
const REAL_CYCLES_KEY = "sqwidix:cycles_real";
const FOLDER: FolderDto = { id: "a3557a15-d28c-40dc-9cef-0920afc35747", name: "Fixture repo" };
const FOLDER_TOKEN = "sha256:0123456789abcdef";

const labels = {
  en: {
    modelDialog: "Select model",
    currentModel: "Local review",
    nextModel: "Local notes",
    manageModels: "Manage models…",
    settingsDialog: "Settings",
    settingsModelsTab: "Models & keys",
    settingsModelHeading: "Model selection",
    backToWork: "Back to work",
    message: "Message",
    stop: "Stop",
    noFolderBlocked: "Select a project folder to start a cycle.",
    checkingBlocked: "Checking the engine — try again in a moment.",
    unavailableBlocked: "The engine is unavailable. Check the connection in Settings.",
    retryCycleStatus: "Retry cycle status",
    addProject: "Add project",
    engineClosed: "Local core · network closed",
    engineChecking: "Checking engine…",
    folderName: "Fixture repo",
  },
  ru: {
    modelDialog: "Выбор модели",
    currentModel: "Локальное ревью",
    nextModel: "Локальные заметки",
    manageModels: "Настроить модели…",
    settingsDialog: "Настройки",
    settingsModelsTab: "Модели и ключи",
    settingsModelHeading: "Выбор модели",
    backToWork: "Назад к работе",
    message: "Сообщение",
    stop: "Остановить",
    noFolderBlocked: "Выберите папку проекта, чтобы запустить цикл.",
    checkingBlocked: "Проверяю движок — попробуйте через мгновение.",
    unavailableBlocked: "Движок недоступен. Проверьте подключение в настройках.",
    retryCycleStatus: "Повторить проверку статуса",
    addProject: "Добавить проект",
    engineClosed: "Локальное ядро · сеть закрыта",
    engineChecking: "Проверка движка…",
    folderName: "Fixture repo",
  },
} as const;

const invokeFrame = (op: string, fields: Record<string, unknown> = {}): RpcResponse => ({
  ok: true,
  data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" },
});

const unavailableStatus = (): RpcResponse => ({
  ok: false,
  error: { category: "unavailable", code: "engine_unavailable", message: "The local engine is restarting", exitCode: null },
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => { resolve = res; });
  return { promise, resolve };
}

function desktopBridge(options: {
  folders?: FolderDto[];
  choose?: FolderDto | null;
  status?: () => RpcResponse | Promise<RpcResponse>;
  running?: boolean;
} = {}) {
  const status = options.status ?? (() => invokeFrame("cycle.status", {
    cycles: options.running
      ? [{ cycle: "cycle-running", folderId: FOLDER.id, folderToken: FOLDER_TOKEN, state: "running", last_seq: 1, goal: "Fixture cycle" }]
      : [],
  }));
  const rpc = vi.fn<DesktopApiLike["rpc"]>(async (request) => {
    if (request.type === "app.info") return { ok: true, data: { version: "test", platform: "linux", profile: "missing", operations: [] } };
    if (request.type === "folder.list") return { ok: true, data: options.folders ?? [] };
    if (request.type === "folder.choose") return { ok: true, data: options.choose ?? null };
    if (request.type === "invoke" && request.op === "cycle.status") return status();
    if (request.type === "invoke" && request.op === "cycle.diff") return invokeFrame("cycle.diff", { cycle: String(request.params?.cycle ?? ""), entries: [] });
    throw new Error(`Unexpected native request: ${request.type}${request.type === "invoke" ? `:${request.op}` : ""}`);
  });
  const desktop: DesktopApiLike = { rpc, onEvent: () => () => {} };
  return { desktop, rpc };
}

function mountShell(language: "en" | "ru", desktop?: DesktopApiLike) {
  if (language === "ru") localStorage.setItem(LANGUAGE_KEY, "ru");
  return render(
    <LanguageProvider>
      <StudioProvider desktop={desktop}>
        <StudioShell />
      </StudioProvider>
    </LanguageProvider>,
  );
}

function modelChip() {
  const chip = document.querySelector<HTMLButtonElement>(".hc-chip-model");
  expect(chip).toBeTruthy();
  return chip!;
}

async function waitForFolder(name: string) {
  await screen.findByRole("button", { name, exact: true });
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

describe("Composer model popover regressions", () => {
  it.each(["en", "ru"] as const)("opens from the model chip, selects a model, updates the chip and restores focus to it (%s)", (language) => {
    const ui = labels[language];
    mountShell(language);
    const chip = modelChip();
    expect(chip.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByRole("dialog", { name: ui.modelDialog })).toBeNull();
    expect(chip.textContent).toContain(ui.currentModel);

    chip.focus();
    fireEvent.click(chip);
    const popover = screen.getByRole("dialog", { name: ui.modelDialog });
    expect(chip.getAttribute("aria-expanded")).toBe("true");

    const row = within(popover).getByRole("option", { name: ui.nextModel });
    row.focus();
    expect(document.activeElement).toBe(row);
    fireEvent.click(row);

    expect(screen.queryByRole("dialog", { name: ui.modelDialog })).toBeNull();
    expect(chip.getAttribute("aria-expanded")).toBe("false");
    expect(chip.textContent).toContain(ui.nextModel);
    expect(chip.textContent).not.toContain(ui.currentModel);
    expect(document.activeElement).toBe(chip);
  });

  it.each(["en", "ru"] as const)("closes the model popover on Escape and returns focus to the model chip (%s)", (language) => {
    const ui = labels[language];
    mountShell(language);
    const chip = modelChip();
    chip.focus();
    fireEvent.click(chip);
    expect(chip.getAttribute("aria-expanded")).toBe("true");
    const popover = screen.getByRole("dialog", { name: ui.modelDialog });
    const row = within(popover).getByRole("option", { name: ui.nextModel });
    row.focus();
    expect(document.activeElement).toBe(row);

    fireEvent.keyDown(row, { key: "Escape" });

    expect(screen.queryByRole("dialog", { name: ui.modelDialog })).toBeNull();
    expect(chip.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(chip);
  });

  it.each(["en", "ru"] as const)("outside pointerdown/mousedown closes the popover without discarding the draft or stealing focus (%s)", (language) => {
    const ui = labels[language];
    mountShell(language);
    const chip = modelChip();
    const message = screen.getByRole<HTMLTextAreaElement>("textbox", { name: ui.message });
    fireEvent.change(message, { target: { value: "Keep this draft" } });

    fireEvent.click(chip);
    expect(screen.getByRole("dialog", { name: ui.modelDialog })).toBeTruthy();
    // Simulate a real pointer click landing on the already typed-in textarea.
    message.focus();
    fireEvent.pointerDown(message);
    expect(screen.queryByRole("dialog", { name: ui.modelDialog })).toBeNull();
    expect(chip.getAttribute("aria-expanded")).toBe("false");
    expect(message.value).toBe("Keep this draft");
    expect(document.activeElement).toBe(message);

    fireEvent.click(chip);
    expect(screen.getByRole("dialog", { name: ui.modelDialog })).toBeTruthy();
    const modeChip = document.querySelector<HTMLButtonElement>(".hc-chip-mode");
    expect(modeChip).toBeTruthy();
    modeChip!.focus();
    expect(screen.getByRole("dialog", { name: ui.modelDialog })).toBeTruthy();
    fireEvent.mouseDown(modeChip!);
    expect(screen.queryByRole("dialog", { name: ui.modelDialog })).toBeNull();
    expect(chip.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(modeChip);
  });

  it.each(["en", "ru"] as const)("Manage models closes the model popover and opens the Settings models flow without an orphan popover (%s)", async (language) => {
    const ui = labels[language];
    mountShell(language);
    const chip = modelChip();
    fireEvent.click(chip);
    const popover = screen.getByRole("dialog", { name: ui.modelDialog });
    fireEvent.click(within(popover).getByRole("button", { name: ui.manageModels }));

    const settings = await screen.findByRole("dialog", { name: ui.settingsDialog }, { timeout: 5000 });
    expect(screen.queryByRole("dialog", { name: ui.modelDialog })).toBeNull();
    expect(chip.getAttribute("aria-expanded")).toBe("false");
    expect(within(settings).getByRole("tab", { name: ui.settingsModelsTab, selected: true })).toBeTruthy();
    expect(within(settings).getByRole("heading", { name: ui.settingsModelHeading })).toBeTruthy();

    fireEvent.click(within(settings).getByRole("button", { name: ui.backToWork }));
    expect(screen.queryByRole("dialog", { name: ui.settingsDialog })).toBeNull();
    expect(screen.queryByRole("dialog", { name: ui.modelDialog })).toBeNull();
    expect(chip.getAttribute("aria-expanded")).toBe("false");
  });

  it.each(["en", "ru"] as const)("shows the missing-folder blocked notice, keeps it while true, and clears stale copies on draft edit or folder selection (%s)", async (language) => {
    const ui = labels[language];
    localStorage.setItem(REAL_CYCLES_KEY, "true");
    const bridge = desktopBridge({ folders: [], choose: FOLDER });
    mountShell(language, bridge.desktop);
    await screen.findByText(ui.engineClosed);
    const message = screen.getByRole<HTMLTextAreaElement>("textbox", { name: ui.message });

    fireEvent.change(message, { target: { value: "Start a cycle" } });
    fireEvent.keyDown(message, { key: "Enter" });
    expect(screen.getByText(ui.noFolderBlocked)).toBeTruthy();
    await act(async () => {});
    expect(screen.getByText(ui.noFolderBlocked)).toBeTruthy();

    fireEvent.change(message, { target: { value: "Start a cycle now" } });
    expect(screen.queryByText(ui.noFolderBlocked)).toBeNull();

    fireEvent.keyDown(message, { key: "Enter" });
    expect(screen.getByText(ui.noFolderBlocked)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: ui.addProject }));
    await waitFor(() => expect(screen.queryByText(ui.noFolderBlocked)).toBeNull());
  });

  it.each(["en", "ru"] as const)("clears a stale blocked notice when the engine status finishes loading and keeps it while pending (%s)", async (language) => {
    const ui = labels[language];
    localStorage.setItem(REAL_CYCLES_KEY, "true");
    const pending = deferred<RpcResponse>();
    const bridge = desktopBridge({ folders: [FOLDER], status: () => pending.promise });
    mountShell(language, bridge.desktop);
    await waitForFolder(ui.folderName);
    await screen.findByText(ui.engineChecking);
    const message = screen.getByRole<HTMLTextAreaElement>("textbox", { name: ui.message });

    fireEvent.change(message, { target: { value: "Start when the engine is ready" } });
    fireEvent.keyDown(message, { key: "Enter" });
    expect(screen.getByText(ui.checkingBlocked)).toBeTruthy();
    await act(async () => {});
    expect(screen.getByText(ui.checkingBlocked)).toBeTruthy();

    await act(async () => {
      pending.resolve(invokeFrame("cycle.status", { cycles: [] }));
      await pending.promise;
    });
    await waitFor(() => expect(screen.queryByText(ui.checkingBlocked)).toBeNull());
  });

  it.each(["en", "ru"] as const)("clears a stale blocked notice after engine status recovers and keeps it while unavailable (%s)", async (language) => {
    const ui = labels[language];
    localStorage.setItem(REAL_CYCLES_KEY, "true");
    let calls = 0;
    const bridge = desktopBridge({
      folders: [FOLDER],
      status: () => (++calls === 1 ? unavailableStatus() : invokeFrame("cycle.status", { cycles: [] })),
    });
    mountShell(language, bridge.desktop);
    await waitForFolder(ui.folderName);
    const retry = await screen.findByRole("button", { name: ui.retryCycleStatus });
    const message = screen.getByRole<HTMLTextAreaElement>("textbox", { name: ui.message });

    fireEvent.change(message, { target: { value: "Start when the engine is back" } });
    fireEvent.keyDown(message, { key: "Enter" });
    expect(screen.getByText(ui.unavailableBlocked)).toBeTruthy();
    await act(async () => {});
    expect(screen.getByText(ui.unavailableBlocked)).toBeTruthy();

    fireEvent.click(retry);
    await waitFor(() => expect(screen.queryByText(ui.unavailableBlocked)).toBeNull());
    expect(screen.queryByRole("button", { name: ui.retryCycleStatus })).toBeNull();
  });

  it.each(["en", "ru"] as const)("Escape without an open composer popover keeps textarea focus and does not stop or start the running cycle (%s)", async (language) => {
    const ui = labels[language];
    localStorage.setItem(REAL_CYCLES_KEY, "true");
    const bridge = desktopBridge({ folders: [FOLDER], running: true });
    mountShell(language, bridge.desktop);
    await waitForFolder(ui.folderName);
    await waitFor(() => expect(document.querySelector(".hc-send.hc-send-stop")).toBeTruthy());
    const stop = document.querySelector<HTMLButtonElement>(".hc-send.hc-send-stop")!;
    expect(stop.getAttribute("aria-label")).toBe(ui.stop);
    const message = screen.getByRole<HTMLTextAreaElement>("textbox", { name: ui.message });
    fireEvent.change(message, { target: { value: "Keep this running" } });
    message.focus();
    const before = bridge.rpc.mock.calls.length;

    fireEvent.keyDown(message, { key: "Escape" });

    expect(document.activeElement).toBe(message);
    expect(message.value).toBe("Keep this running");
    expect(screen.queryByRole("dialog", { name: ui.modelDialog })).toBeNull();
    expect(document.querySelector(".hc-send.hc-send-stop")).toBe(stop);
    const after = bridge.rpc.mock.calls.slice(before);
    const cycleAction = after.filter(([request]) =>
      (request.type === "invoke" && /^cycle\.(stop|start)/.test(request.op)) ||
      request.type === "stream.start" ||
      request.type === "stream.stop" ||
      request.type === "confirm.request");
    expect(cycleAction).toEqual([]);
  });
});
