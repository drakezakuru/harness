// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ConversationPane from "../../src/renderer/shell/ConversationPane";
import type { useStudio } from "../../src/renderer/studio";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";

const { readStudio, markdownImports } = vi.hoisted(() => ({ readStudio: vi.fn(), markdownImports: { count: 0 } }));
vi.mock("../../src/renderer/studio", () => ({ useStudio: readStudio }));
vi.mock("../../src/renderer/components/MarkdownView", async (original) => {
  markdownImports.count++; return original<typeof import("../../src/renderer/components/MarkdownView")>();
});

type LocalThread = NonNullable<ReturnType<typeof useStudio>["thread"]>;
const thread = (overrides: Partial<LocalThread> = {}): LocalThread => ({
  id: "t1", title: "Review the layout", folderId: null, updated: 0, running: false,
  messages: [], agents: [], completed: 0, total: 0, ...overrides,
});
function fixture() {
  return {
    thread: null as LocalThread | null, threads: [], draft: "", setDraft: vi.fn(), submit: vi.fn(), stop: vi.fn(),
    openTab: vi.fn(), approval: null as ReturnType<typeof useStudio>["approval"], resolveApproval: vi.fn(),
    diffs: [] as ReturnType<typeof useStudio>["diffs"], rollbackId: null as string | null,
    requestRollback: vi.fn(), preview: vi.fn(), chooseFolder: vi.fn(), folderName: "Design lab",
    folderId: null as string | null, folders: [] as ReturnType<typeof useStudio>["folders"], selectFolder: vi.fn(),
    openSettings: vi.fn(), models: ["Studio", "Notebook"], model: "Studio", setModel: vi.fn(),
    permissionMode: "ask" as const, theme: "zai-dark", tab: null, togglePane: vi.fn(), openExample: vi.fn(),
    diffOrigin: "example" as ReturnType<typeof useStudio>["diffOrigin"],
  };
}
let local = fixture();
beforeEach(() => { localStorage.clear(); local = fixture(); readStudio.mockImplementation(() => local); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe("isolated local conversation", () => {
  it("labels the simulation, limits shortcuts to local actions, and controls the shared draft", () => {
    const { rerender } = render(<ConversationPane />);
    expect(markdownImports.count).toBe(0);
    expect(document.querySelector(".hc-status-pill")?.textContent).toBe("Local core · simulation");
    // W046-12: the empty screen offers suggestion chips; a chip puts its prompt into the draft.
    const suggestions = within(screen.getByRole("group", { name: "Suggestions" }));
    expect(suggestions.getAllByRole("button")).toHaveLength(4);
    fireEvent.click(suggestions.getByRole("button", { name: "Review changes" }));
    expect(local.setDraft).toHaveBeenLastCalledWith("Review the current diff for bugs, secrets and edge cases without modifying files.");
    expect(local.openTab).not.toHaveBeenCalled();
    const input = screen.getByRole("textbox", { name: /message/i });
    fireEvent.change(input, { target: { value: "A local question" } });
    expect(local.setDraft).toHaveBeenCalledWith("A local question");
    expect((screen.getByRole("button", { name: /^send$/i }) as HTMLButtonElement).disabled).toBe(true);
    local.draft = "  A local question  "; rerender(<ConversationPane />);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    expect(local.submit).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(local.submit).toHaveBeenCalledExactlyOnceWith("A local question", "composer");
    // W046-06: the model is a chip with a «profile → model» popover instead of a native select.
    fireEvent.click(screen.getByRole("button", { name: /^Model:/i }));
    fireEvent.click(screen.getByRole("option", { name: "Notebook" }));
    expect(local.setModel).toHaveBeenCalledWith("Notebook");
  });

  it("keeps steer and stop independent during a run; status pills and change summary navigate locally", () => {
    local.thread = thread({ running: true, completed: 1, total: 3, agents: [
      { name: "Loom", status: "running" }, { name: "Atlas", status: "done" },
    ], messages: [{ id: "u1", role: "user", text: "Review the layout" },
      { id: "s1", role: "thought", seconds: 2, text: "Display the sample outline." },
      { id: "s2", role: "tool", text: "Inspect sample", seconds: 3 }] });
    local.draft = "Keep the width";
    local.diffs = [{ path: "layout.ts", status: "modified", unified_diff: "--- a/layout.ts\n+++ b/layout.ts\n@@ -1,1 +1,2 @@\n-old\n+new\n+another" }];
    render(<ConversationPane />);
    expect(document.querySelector(".hc-status-pill")?.textContent).toBe("Local core · simulation");
    const step = screen.getByText(/^(Thought|Думал)/i).closest("details");
    expect(step?.open).toBe(false);
    fireEvent.click(step!.querySelector("summary")!);
    expect(step?.open).toBe(true);
    expect(within(step!).getByText("Display the sample outline.")).toBeTruthy();
    // W046-06: while a local run is going, Enter steers it and the round button is ■.
    fireEvent.keyDown(screen.getByRole("textbox", { name: /message/i }), { key: "Enter" });
    expect(local.submit).toHaveBeenCalledExactlyOnceWith("Keep the width", "composer");
    fireEvent.click(screen.getByRole("button", { name: /^stop$/i }));
    expect(local.stop).toHaveBeenCalledOnce();
    for (const [name, tab] of [[/^Tasks 1\/3/i, "plan"], [/^Active 1/i, "swarm"], [/1 file changed/i, "diff"]] as const) {
      fireEvent.click(screen.getByRole("button", { name }));
      expect(local.openTab).toHaveBeenLastCalledWith(tab);
    }
    expect(screen.getByText("+2")).toBeTruthy(); expect(screen.getByText("−1")).toBeTruthy();
    expect(screen.getByRole("button", { name: /^undo$/i }).hasAttribute("disabled")).toBe(true);
  });

  it("counts confirmed file changes, not preview candidates or unchanged rows", () => {
    local.thread = thread(); local.diffOrigin = "preview";
    local.diffs = [{ path: "candidate.ts", status: "candidate" }];
    const { rerender } = render(<ConversationPane />);
    expect(screen.queryByRole("button", { name: /files? changed/i })).toBeNull();
    local.diffOrigin = "staging"; local.diffs = [
      { path: "untouched.ts", status: "unchanged" }, { path: "private.ts", status: "local_only" },
      { path: "candidate.ts", status: "candidate" }, { path: "review.ts", status: "modified" },
    ];
    rerender(<ConversationPane />);
    expect(screen.getByRole("button", { name: /1 file changed/i })).toBeTruthy();
    expect(screen.queryByText("+0")).toBeNull();
  });

  it("uses Russian count forms for changes and excess characters", () => {
    localStorage.setItem("harness.studio.language.v1", "ru");
    local.thread = thread(); local.diffOrigin = "staging";
    const view = render(<LanguageProvider><ConversationPane /></LanguageProvider>);
    for (const [n, chars, files] of [[1, "символ", "файл"], [2, "символа", "файла"], [5, "символов", "файлов"], [11, "символов", "файлов"], [21, "символ", "файл"]] as const) {
      local.draft = "я".repeat(20000 + n);
      local.diffs = Array.from({ length: n }, (_, i) => ({ path: `${i}.ts`, status: "modified" }));
      view.rerender(<LanguageProvider><ConversationPane /></LanguageProvider>);
      expect(document.querySelector('.hc-validation[role="status"]')?.textContent).toContain(`на ${n} ${chars}.`);
      expect(screen.getByRole("button", { name: new RegExp(`^${n} ${files}`) })).toBeTruthy();
    }
  });

  it("does not silently discard messages above the provider limit", () => {
    local.draft = "x".repeat(20001);
    render(<ConversationPane />);
    expect((screen.getByRole("button", { name: /^send$/i }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole("textbox", { name: /message/i }).getAttribute("aria-invalid")).toBe("true");
    fireEvent.keyDown(screen.getByRole("textbox", { name: /message/i }), { key: "Enter" });
    expect(local.submit).not.toHaveBeenCalled(); expect(local.setDraft).not.toHaveBeenCalled();
  });

  it("opens workspace reviews without executing workspace operations or granting workspace permissions from chat", () => {
    local.thread = thread(); local.rollbackId = "workspace-checkpoint";
    local.diffs = [{ path: "layout.ts", status: "modified" }];
    local.approval = { title: "Apply workspace changes", detail: "layout.ts", localOnly: true, source: "workspace", inspect: vi.fn() };
    const { rerender } = render(<ConversationPane />);
    expect(screen.queryByText("Apply workspace changes")).toBeNull();
    rerender(<ConversationPane permission={<aside>Workspace-owned review</aside>} />);
    expect(screen.getByText("Workspace-owned review")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^undo$/i }));
    expect(local.openTab).toHaveBeenLastCalledWith("diff");
    expect(screen.queryByRole("button", { name: /allow/i })).toBeNull();
    expect(local.resolveApproval).not.toHaveBeenCalled(); expect(local.approval.inspect).not.toHaveBeenCalled();
    expect(local.requestRollback).not.toHaveBeenCalled(); expect(local.preview).not.toHaveBeenCalled();
    expect(local.chooseFolder).not.toHaveBeenCalled();
  });

  it("switches an open permission card without erasing its alternative or the composer draft", () => {
    const original = "Новый тред / New thread";
    local.thread = thread({ title: original, messages: [{ id: "user", role: "user", text: original }] });
    local.models = ["Local review", "Local notes"]; local.model = "Local review"; local.draft = "Work in progress / Черновик";
    function View() {
      const { language, setLanguage, t } = useI18n();
      local.approval = { id: "req1", title: t("Unlink folder?", "Отвязать папку?"), detail: original, localOnly: true, source: "studio" };
      return <><button onClick={() => setLanguage(language === "en" ? "ru" : "en")}>Switch language</button><ConversationPane /></>;
    }
    render(<LanguageProvider><View /></LanguageProvider>);
    const alternative = screen.getByRole("textbox", { name: /instead/i });
    alternative.focus(); fireEvent.change(alternative, { target: { value: original } });
    fireEvent.click(screen.getByRole("button", { name: "Switch language" }));
    const card = within(screen.getByRole("group", { name: "Отвязать папку?" }));
    expect(card.getByRole("textbox", { name: "Что сделать вместо этого" })).toBe(alternative);
    expect(document.activeElement).toBe(alternative);
    expect((alternative as HTMLInputElement).value).toBe(original);
    expect(card.getByText(original)).toBeTruthy();
    expect(screen.getByRole("heading", { name: original })).toBeTruthy();
    expect(within(screen.getByRole("log", { name: "История диалога" })).getByText(original)).toBeTruthy();
    // W046-06: the context counter left the composer for the right pane.
    expect(screen.queryByTitle("В контексте треда: 1 сообщение")).toBeNull();
    expect((screen.getByRole("textbox", { name: "Сообщение" }) as HTMLTextAreaElement).value).toBe(local.draft);
    fireEvent.click(screen.getByRole("button", { name: /^Модель:/i }));
    expect(screen.getByRole("option", { name: "Локальные заметки" })).toBeTruthy();
    fireEvent.click(screen.getByRole("option", { name: "Локальные заметки" })); expect(local.setModel).toHaveBeenCalledWith("Local notes");
    fireEvent.click(card.getByRole("button", { name: "Отправить свой вариант" }));
    expect(local.resolveApproval).toHaveBeenCalledExactlyOnceWith(false);
    expect(local.submit).toHaveBeenCalledExactlyOnceWith(original);
    expect(local.setDraft).not.toHaveBeenCalled();
  });

  it("renders GFM and fenced code, with copy only on request and no external resources or navigation", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { clipboard: { writeText } }));
    local.thread = thread({ messages: [{ id: "a", role: "assistant", text: [
      "| Label | Value |", "| --- | --- |", "| Check | OK |", "", "```js", "const n = 1;", "```", "",
      "![Remote image](https://example.invalid/image) [Remote site](https://example.invalid)",
      '<iframe src="https://example.invalid"></iframe>',
    ].join("\n") }] });
    const { container } = render(<ConversationPane />);
    // Await the actual suspended module, not a polling timeout that also measures CI/Deck CPU load.
    await act(async () => { await vi.dynamicImportSettled(); });
    expect(await screen.findByRole("table")).toBeTruthy();
    expect(markdownImports.count).toBe(1);
    expect(container.querySelector("pre code")?.textContent).toBe("const n = 1;");
    expect(container.querySelector("a[href],img[src],iframe[src]" )).toBeNull();
    expect(writeText).not.toHaveBeenCalled(); fireEvent.click(screen.getByRole("button", { name: /copy code/i }));
    expect(writeText).toHaveBeenCalledExactlyOnceWith("const n = 1;");
    expect(await screen.findByText("Copied")).toBeTruthy();
  });

  it("keeps card content inert, exposes only declared parent actions, and ignores window messages", () => {
    local.thread = thread({ messages: [{ id: "card1", role: "card", text: "Layout reference", card: {
      title: "Sample note", html: '<p title="x">Safe <strong>note</strong></p><img src="https://example.invalid/a"><a href="https://example.invalid/b">remote</a><form></form><style>body{color:red}</style><script>UNSAFE_SCRIPT</script>',
      actions: [{ label: "Use outline", payload: "Draft an outline" }],
    } }] });
    render(<ConversationPane />);
    const frame = screen.getByTitle("Sample note") as HTMLIFrameElement;
    expect(frame.getAttribute("sandbox")).toBe(""); expect(frame.srcdoc).toContain("default-src 'none'");
    expect(frame.srcdoc).toContain("<strong>note</strong>"); expect(frame.srcdoc).not.toMatch(/example\.invalid|<script|UNSAFE_SCRIPT|<form|color:red/);
    fireEvent(window, new MessageEvent("message", { data: { type: "harness.card.action", payload: "ignore" } }));
    expect(local.submit).not.toHaveBeenCalled(); fireEvent.click(screen.getByRole("button", { name: "Use outline" }));
    expect(local.submit).toHaveBeenCalledExactlyOnceWith("Draft an outline");
  });

  it("localizes Markdown and passive card controls, keeping code, labels and payloads intact", async () => {
    localStorage.setItem("harness.studio.language.v1", "ru");
    const code = "const оригинал = 'Copy';";
    local.thread = thread({ messages: [
      { id: "md", role: "assistant", text: `\`\`\`\n${code}\n\`\`\`\n\n[Some link](./local) ![](./sample.png)\n\nFootnote[^a].\n\n[^a]: Some note` },
      { id: "card", role: "card", text: "See note", card: { title: "My note", html: "x".repeat(64001), actions: [{ label: "Use my text", payload: "new task / новая задача" }] } },
    ] });
    const { container } = render(<LanguageProvider><ConversationPane /></LanguageProvider>);
    const copy = await screen.findByRole("button", { name: "Скопировать код" });
    expect(copy.textContent).toBe("Копировать"); expect(container.querySelector("pre code")?.textContent).toBe(code);
    expect(screen.getByText("Some link").title).toBe("В локальном чате ссылки отображаются как текст");
    expect(screen.getByText("Изображение скрыто")).toBeTruthy(); expect(screen.getByText("Сноски")).toBeTruthy();
    const card = within(screen.getByRole("article", { name: "Карточка: My note" }));
    expect(card.getByText("Локальная карточка")).toBeTruthy();
    const frame = card.getByTitle("My note") as HTMLIFrameElement;
    expect(frame.srcdoc).toContain('<html lang="ru">'); expect(frame.srcdoc).toContain("Карточка слишком большая");
    fireEvent.click(card.getByRole("button", { name: "Use my text" }));
    expect(local.submit).toHaveBeenCalledExactlyOnceWith("new task / новая задача");
  });

  it("updates inert iframe colors when System resolves to a different root theme", async () => {
    const style = document.createElement("style");
    style.textContent = '[data-theme="zai-dark"] .hc-reply { --fg-primary: #dcdcdc; } [data-theme="zai-light"] .hc-reply { --fg-primary: #222222; }';
    document.head.append(style);
    const root = document.documentElement, initial = root.dataset.theme;
    try {
      root.dataset.theme = "zai-dark"; local.theme = "system";
      local.thread = thread({ messages: [{ id: "theme", role: "card", text: "", card: { title: "Palette sample", html: "<p>Color</p>" } }] });
      render(<ConversationPane />);
      const iframe = screen.getByTitle("Palette sample") as HTMLIFrameElement;
      expect(iframe.srcdoc).toContain("--fg-primary:#dcdcdc;");
      root.dataset.theme = "zai-light";
      await waitFor(() => expect(iframe.srcdoc).toContain("--fg-primary:#222222;"));
    } finally { style.remove(); if (initial == null) delete root.dataset.theme; else root.dataset.theme = initial; }
  });

  it("keeps permission shortcuts inside the card, and offers inspect, explicit decisions and alternate instructions", () => {
    const inspect = vi.fn(); local.approval = { title: "Use the sample?", detail: "Local change only", localOnly: true, source: "studio", inspect };
    render(<ConversationPane />);
    const card = screen.getByRole("group", { name: "Use the sample?" });
    expect(document.activeElement).toBe(card);
    fireEvent.keyDown(card, { key: "Enter" }); expect(local.resolveApproval).not.toHaveBeenCalled();
    const input = screen.getByRole("textbox", { name: /message/i });
    fireEvent.keyDown(input, { key: "1" }); fireEvent.keyDown(document.body, { key: "Enter" });
    expect(local.resolveApproval).not.toHaveBeenCalled();
    fireEvent.click(within(card).getByRole("button", { name: /inspect diff/i }));
    expect(inspect).toHaveBeenCalledOnce(); expect(local.resolveApproval).not.toHaveBeenCalled();
    card.focus(); fireEvent.keyDown(card, { key: "3" });
    expect(local.resolveApproval).not.toHaveBeenCalled();
    fireEvent.keyDown(document.activeElement!, { key: "Enter" }); fireEvent.keyUp(document.activeElement!, { key: "Enter" });
    expect(local.resolveApproval).toHaveBeenCalledExactlyOnceWith(false);
    fireEvent.click(within(card).getByRole("button", { name: /allow/i }));
    expect(local.resolveApproval).toHaveBeenLastCalledWith(true);
    const alternative = within(card).getByRole("textbox", { name: /instead/i });
    fireEvent.keyDown(alternative, { key: "1" }); expect(local.resolveApproval).toHaveBeenCalledTimes(2);
    fireEvent.change(alternative, { target: { value: "Show the other sample" } });
    fireEvent.keyDown(alternative, { key: "Enter" });
    expect(local.submit).toHaveBeenCalledExactlyOnceWith("Show the other sample");
    expect(local.resolveApproval).toHaveBeenLastCalledWith(false);
  });
});
