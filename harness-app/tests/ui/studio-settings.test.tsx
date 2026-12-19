// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import SettingsView from "../../src/renderer/settings/SettingsView";
import { StudioProvider, useStudio } from "../../src/renderer/studio";
import type { RpcRequest, RpcResponse } from "../../src/shared/ipc";

vi.mock("../../src/renderer/studio", async importActual => {
  const actual = await importActual<typeof import("../../src/renderer/studio")>();
  return { ...actual, useStudio: vi.fn(actual.useStudio) };
});
const readStudio = vi.mocked(useStudio);
afterEach(() => { cleanup(); readStudio.mockReset(); localStorage.clear(); });

function RealHost() {
  const { openSettings, approval, resolveApproval } = useStudio();
  return <>
    <button onClick={() => openSettings("resources")}>Resource profile</button>
    <button onClick={() => openSettings("workspaces")}>Folders</button>
    {approval && <button onClick={() => resolveApproval(true)}>{approval.title}</button>}
    <SettingsView />
  </>;
}

function setup(initial: string | null = "appearance", overrides: Record<string, unknown> = {}) {
  const actions = {
    setTheme: vi.fn(), setFontSize: vi.fn(), setCodeFontSize: vi.fn(), setModel: vi.fn(),
    chooseFolder: vi.fn(async () => {}), forgetFolder: vi.fn(), selectFolder: vi.fn(),
    loadResources: vi.fn(async () => {}), requestResources: vi.fn(), openTab: vi.fn(),
  };
  function Host() {
    const [settings, setSettings] = useState(initial);
    const snapshot: Partial<ReturnType<typeof useStudio>> = {
      settings, openSettings: (section = "appearance") => setSettings(section), closeSettings: () => setSettings(null),
      theme: "zai-dark", fontSize: 14, codeFontSize: 13, models: ["Studio", "Local"], model: "Studio",
      permissionMode: "ask", folders: [], folderId: null, native: false, info: null,
      thread: null, threads: [], resources: { tasksMax: 64, memoryMaxMib: 2048, cpuQuotaPercent: 100 },
      ...actions, ...overrides,
    };
    readStudio.mockReturnValue(snapshot as ReturnType<typeof useStudio>);
    return <><button onClick={() => setSettings("appearance")}>Open settings</button><SettingsView /></>;
  }
  render(<LanguageProvider><Host /></LanguageProvider>);
  return actions;
}

describe("Settings & Ops", () => {
  it("opens a labelled modal, switches sections by keyboard, and restores focus on Escape", () => {
    setup(null);
    const opener = screen.getByRole("button", { name: "Open settings" });
    opener.focus();
    fireEvent.click(opener);
    const dialog = screen.getByRole("dialog", { name: "Settings" });
    expect(dialog.contains(document.activeElement)).toBe(true);
    const tabs = within(dialog).getAllByRole("tab");
    expect(tabs).toHaveLength(13);
    tabs[0]!.focus();
    fireEvent.keyDown(tabs[0]!, { key: "ArrowDown" });
    const nextTab = screen.getByRole("tab", { name: /Appearance/ });
    expect(document.activeElement).toBe(nextTab);
    expect(nextTab.getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("tabpanel", { name: /Appearance/ })).toBeTruthy();
    fireEvent.keyDown(nextTab, { key: "End" });
    expect(screen.getByRole("tab", { name: "Nodes and diagnostics" }).getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(opener);
  });

  it("exposes five labelled themes and separate 12–18 px controls", () => {
    const actions = setup();
    expect(screen.getAllByRole("radio")).toHaveLength(5);
    expect((screen.getByRole("radio", { name: "Zai Dark" }) as HTMLInputElement).checked).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: "System" }));
    expect(actions.setTheme).toHaveBeenCalledWith("system");
    const ui = screen.getByRole("slider", { name: "Interface font size" });
    const code = screen.getByRole("slider", { name: "Code font size" });
    expect([ui.getAttribute("min"), ui.getAttribute("max")]).toEqual(["12", "18"]);
    fireEvent.change(ui, { target: { value: "17" } });
    fireEvent.change(code, { target: { value: "15" } });
    expect(actions.setFontSize).toHaveBeenCalledWith(17);
    expect(actions.setCodeFontSize).toHaveBeenCalledWith(15);
  });

  it("switches languages in place and remembers the choice when the provider reopens", () => {
    setup();
    const dialog = screen.getByRole("dialog", { name: "Settings" });
    const panel = screen.getByRole("tabpanel", { name: "Appearance" });
    const tab = screen.getByRole("tab", { name: "Appearance", selected: true });
    const select = screen.getByRole("combobox", { name: "Interface language" }) as HTMLSelectElement;
    expect(select.value).toBe("en");
    expect(Array.from(select.options, option => [option.text, option.value, option.lang])).toEqual([
      ["English", "en", "en"], ["Русский", "ru", "ru"],
    ]);
    select.focus();
    fireEvent.change(select, { target: { value: "ru" } });
    expect(screen.getByRole("dialog", { name: "Настройки" })).toBe(dialog);
    expect(screen.getByRole("tabpanel", { name: "Внешний вид" })).toBe(panel);
    expect(screen.getByRole("tab", { name: "Внешний вид", selected: true })).toBe(tab);
    expect(screen.getByRole("combobox", { name: "Язык интерфейса" })).toBe(select);
    expect(document.activeElement).toBe(select);
    expect(tab.title).toBe("Внешний вид");
    expect(screen.getByRole("group", { name: "Тема" })).toBeTruthy();
    expect(screen.getByRole("slider", { name: "Шрифт интерфейса" }).getAttribute("aria-valuetext")).toBe("14 пикселей");
    expect(screen.getByRole("region", { name: "Образец шрифтов" })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Назад к работе/ })).toBeTruthy();
    cleanup();
    setup();
    const restored = screen.getByRole("combobox", { name: "Язык интерфейса" }) as HTMLSelectElement;
    expect(restored.value).toBe("ru");
    restored.focus();
    fireEvent.change(restored, { target: { value: "en" } });
    expect(screen.getByRole("combobox", { name: "Interface language" })).toBe(document.activeElement);
    expect(screen.getByRole("slider", { name: "Interface font size" }).getAttribute("aria-valuetext")).toBe("14 pixels");
  });

  it("labels every Russian settings page and empty states without translating model IDs or folder names", async () => {
    setup("appearance", { native: true, folders: [{ id: "f1", name: "UI.sketch" }], model: "unknown" });
    fireEvent.change(screen.getByRole("combobox", { name: "Interface language" }), { target: { value: "ru" } });
    const nav = within(screen.getByRole("tablist", { name: "Разделы настроек" }));
    const pages = [
      ["Общие", "Папки проектов"],
      ["Внешний вид", "Типографика"],
      ["Модели", "Выбор модели"],
      ["Клавиши", "Сочетания клавиш"],
      ["Доступ и песочница", "Подтверждение в диалоге"],
      ["Память", "Память проекта"],
      ["Субагенты", "Субагенты"],
      // These three pages are one list under the page heading (no inner section title).
      ["Скиллы и плагины", "Скиллы и плагины"],
      ["MCP-серверы", "MCP-серверы"],
      ["Хуки и команды", "Хуки и команды"],
      ["Пресеты сессий", "Пресеты сессий"],
      ["Статистика", "Локальные счётчики"],
      ["Узлы и диагностика", "Диагностика и экспорт"],
    ] as const;
    expect(nav.getAllByRole("tab")).toHaveLength(pages.length);
    for (const [name, detail] of pages) {
      const tab = nav.getByRole("tab", { name });
      fireEvent.click(tab);
      expect(tab.title).toBe(name);
      const panel = within(screen.getByRole("tabpanel", { name }));
      expect(panel.getByRole("heading", { level: 1, name })).toBeTruthy();
      expect(panel.getByRole("heading", { name: detail })).toBeTruthy();
      // The template list is loaded asynchronously, also in the web preview.
      if (name === "Субагенты") expect(await screen.findByRole("list", { name: "Свои субагенты" })).toBeTruthy();
      if (name === "Пресеты сессий") expect(panel.getByRole("list", { name: "Пресеты сессий" })).toBeTruthy();
      if (name === "Узлы и диагностика") expect(panel.getByText("Источники не подключены")).toBeTruthy();
      if (name === "Общие") expect(panel.getByRole("button", { name: "Отвязать UI.sketch" }).title).toBe("Отвязать UI.sketch");
      if (name === "Модели") {
        expect(within(panel.getByLabelText("Модель")).getAllByRole("option").map(option => option.textContent)).toEqual(["Не выбрана", "Studio", "Local"]);
        expect(within(panel.getByLabelText("Режим разрешений")).getAllByRole("option").map(option => option.textContent)).toEqual(["только чтение (read-only)", "спрашивать", "полный доступ"]);
      }
      if (name === "Статистика") expect(panel.getByText(/Диалогов пока нет/)).toBeTruthy();
    }
  });

  it("requests confirmation only for changed, valid local resource drafts", () => {
    const actions = setup("resources");
    expect(screen.getByText(/local draft/i)).toBeTruthy();
    const tasks = screen.getByRole("spinbutton", { name: /Task limit/ });
    const request = screen.getByRole("button", { name: /Review changes/ }) as HTMLButtonElement;
    expect(request.disabled).toBe(true);
    fireEvent.change(tasks, { target: { value: "31" } });
    expect(request.disabled).toBe(true);
    fireEvent.change(tasks, { target: { value: "80" } });
    expect(actions.requestResources).not.toHaveBeenCalled();
    fireEvent.click(request);
    expect(actions.requestResources).toHaveBeenCalledExactlyOnceWith({ tasksMax: 80, memoryMaxMib: 2048, cpuQuotaPercent: 100 });
    expect(actions.openTab).not.toHaveBeenCalled();
  });

  it("never substitutes invented limits when the local draft is unavailable", async () => {
    const load = vi.fn(async () => { throw new Error("failed"); });
    setup("resources", { resources: null, loadResources: load });
    expect(await screen.findByRole("button", { name: /Try again/ })).toBeTruthy();
    expect(load).toHaveBeenCalledOnce();
    expect(screen.queryByRole("spinbutton")).toBeNull();
  });

  it("distinguishes native folder selection, local selection, and explicit forgetting", () => {
    const actions = setup("workspaces", { native: true, folders: [{ id: "f1", name: "Sketches" }] });
    fireEvent.click(screen.getByRole("button", { name: /Choose folder/ }));
    expect(actions.chooseFolder).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: /Select Sketches/ }));
    expect(actions.selectFolder).toHaveBeenCalledWith("f1");
    fireEvent.click(screen.getByRole("button", { name: /Unlink Sketches/ }));
    expect(actions.forgetFolder).toHaveBeenCalledExactlyOnceWith("f1");
  });

  it.each([
    ["en", "General", "Choose folder", "Choosing a folder…", "Could not open the folder picker. Try again.", "General", "Reading the local profile…", "Could not read the local profile.", "Try again"],
    ["ru", "Общие", "Выбрать папку", "Выбор папки…", "Не удалось открыть выбор папки. Попробуйте ещё раз.", "Общие", "Читаем локальный профиль…", "Не удалось прочитать локальный профиль.", "Повторить чтение"],
  ])("announces pending and failed local reads in %s", async (locale, workspaces, choose, choosing, failed, _resources, reading, unavailable, retry) => {
    let failPicker!: () => void;
    let failRead!: () => void;
    setup("appearance", { native: true, resources: null,
      chooseFolder: () => new Promise<void>((_, reject) => { failPicker = () => reject(new Error("picker")); }),
      loadResources: () => new Promise<void>((_, reject) => { failRead = () => reject(new Error("profile")); }),
    });
    fireEvent.change(screen.getByRole("combobox", { name: "Interface language" }), { target: { value: locale } });
    fireEvent.click(screen.getByRole("tab", { name: workspaces }));
    fireEvent.click(screen.getByRole("button", { name: choose }));
    expect((screen.getByRole("button", { name: choosing }) as HTMLButtonElement).disabled).toBe(true);
    failPicker();
    expect((await screen.findByRole("alert")).textContent).toBe(failed);
    expect(screen.getByRole("status").textContent).toBe(reading);
    failRead();
    expect(await screen.findByRole("button", { name: retry })).toBeTruthy();
    expect(screen.getByRole("status").textContent).toBe(unavailable);
  });

  it("wraps Tab and Shift+Tab inside the dialog", () => {
    setup("appearance");
    const last = screen.getByRole("slider", { name: "Code font size" });
    const first = screen.getByRole("button", { name: /Back to work/ });
    last.focus();
    fireEvent.keyDown(last, { key: "Tab" });
    expect(document.activeElement).toBe(first);
    fireEvent.keyDown(first, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(last);
  });

  it("does not offer a native folder picker in a web preview", () => {
    setup("workspaces");
    expect(screen.queryByRole("button", { name: /Choose folder/ })).toBeNull();
    expect(screen.getByText(/available in the desktop app/i)).toBeTruthy();
  });

  it("integrates with a single shared approval for folder unlinking and local-only resource persistence", async () => {
    const rpc = vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
      if (request.type === "folder.list") return { ok: true, data: [{ id: "f1", name: "Sketches" }] };
      if (request.type === "app.info") return { ok: true, data: { version: "1", platform: "linux", profile: "missing", cli: "test", operations: [] } };
      if (request.type === "folder.forget") return { ok: true, data: true };
      throw new Error(`Unexpected RPC: ${request.type}`);
    });
    render(<StudioProvider desktop={{ rpc, onEvent: () => () => {} }}><RealHost /></StudioProvider>);
    fireEvent.click(screen.getByRole("button", { name: "Resource profile" }));
    const tasks = screen.getByRole("spinbutton", { name: /Task limit/ }) as HTMLInputElement;
    const before = Number(tasks.value);
    const next = before === 500 ? 501 : 500;
    fireEvent.change(tasks, { target: { value: String(next) } });
    fireEvent.click(screen.getByRole("button", { name: /Review changes/ }));
    const resourceApproval = screen.getByRole("button", { name: "Save the local profile?" });
    const storedProfile = () => localStorage.getItem("harness.studio.preferences.v1");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(storedProfile()).toBeNull(); // Reviewing a draft does not initialize storage.
    fireEvent.click(resourceApproval);
    await waitFor(() => expect(JSON.parse(storedProfile()!).resources.tasksMax).toBe(next));
    fireEvent.click(screen.getByRole("button", { name: "Folders" }));
    fireEvent.click(await screen.findByRole("button", { name: /Unlink Sketches/ }));
    const unlinkApproval = screen.getByRole("button", { name: "Unlink folder?" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(rpc.mock.calls.map(([req]) => req.type).sort()).toEqual(["app.info", "folder.list"]);
    fireEvent.click(unlinkApproval);
    await waitFor(() => expect(rpc.mock.calls.map(([req]) => req.type).sort()).toEqual(["app.info", "folder.forget", "folder.list"]));
  });

  it("displays local diagnostics without interpreting a configured profile as a connection", () => {
    setup("nodes", { native: true, info: { version: "1.2.3", platform: "linux", profile: "configured", operations: [] } });
    const content = within(screen.getByRole("tabpanel"));
    expect(content.getByText("1.2.3")).toBeTruthy();
    expect(content.getByText("linux")).toBeTruthy();
    expect(content.getByText("Configured")).toBeTruthy();
    expect(content.queryByText(/SSH connected/i)).toBeNull();
  });

  it("summarises only current studio threads and gives each chart value a text equivalent", () => {
    setup("usage", { threads: [
      { id: "a", title: "Макет", messages: [{}, {}, {}] },
      { id: "b", title: "Правки", messages: [{}] },
    ] });
    const chart = screen.getByRole("list", { name: /Messages by conversation/ });
    const items = within(chart).getAllByRole("listitem");
    expect(items.map(row => row.textContent)).toEqual(["Макет3 messages", "Правки1 message"]);
    expect(screen.getByText("4", { selector: "dd" })).toBeTruthy();
  });

  it("uses Russian plural forms and keeps conversation titles verbatim", () => {
    setup("appearance", { threads: [1, 2, 5, 11, 21].map(count => ({
      id: String(count), title: count === 1 ? "" : `Notes/${count}`, messages: Array(count).fill({}),
    })) });
    fireEvent.change(screen.getByRole("combobox", { name: "Interface language" }), { target: { value: "ru" } });
    fireEvent.click(screen.getByRole("tab", { name: "Статистика" }));
    const chart = within(screen.getByRole("list", { name: "Сообщения по диалогам" }));
    expect(chart.getAllByRole("listitem").map(row => row.textContent)).toEqual([
      "Notes/2121 сообщение", "Notes/1111 сообщений", "Notes/55 сообщений", "Notes/22 сообщения", "Без названия1 сообщение",
    ]);
  });

  it("translates built-in mode labels without changing their values or names supplied by the user", () => {
    const actions = setup("appearance", {models:["Local notes", "my/модель"], model:"Local notes"});
    fireEvent.change(screen.getByRole("combobox", {name:"Interface language"}), {target:{value:"ru"}});
    fireEvent.click(screen.getByRole("tab", {name:"Модели"}));
    expect((screen.getByRole("option", {name:"Локальные заметки"}) as HTMLOptionElement).value).toBe("Local notes");
    expect(screen.getByRole("option", {name:"my/модель"})).toBeTruthy();
    fireEvent.change(screen.getByRole("combobox", {name:"Модель"}), {target:{value:"my/модель"}});
    expect(actions.setModel).toHaveBeenCalledWith("my/модель");
  });

  it("keeps models local and leaves unconnected sections read-only", () => {
    const actions = setup("models");
    fireEvent.change(screen.getByRole("combobox", { name: "Model" }), { target: { value: "Local" } });
    expect(actions.setModel).toHaveBeenCalledExactlyOnceWith("Local");
    for (const name of [/^Appearance$/, /^Statistics$/]) {
      fireEvent.click(screen.getByRole("tab", { name }));
      const panel = within(screen.getByRole("tabpanel"));
      expect(panel.queryByRole("button")).toBeNull();
      expect(panel.queryByRole("link")).toBeNull();
    }
    expect(actions.loadResources).not.toHaveBeenCalled();
    expect(actions.openTab).not.toHaveBeenCalled();
  });
});
