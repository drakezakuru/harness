// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import ConversationTabsPanel from "../../src/renderer/shell/ConversationTabsPanel";
import RightTabbedPane from "../../src/renderer/shell/RightTabbedPane";
import StudioShell from "../../src/renderer/shell/StudioShell";
import { CONVERSATION_TAB_KEYS } from "../../src/renderer/shell/conversationTabs";
import { ParticipantNotesProvider } from "../../src/renderer/studio/participantNotes";
import type { StudioThread, TabId } from "../../src/renderer/studio";

const mockStudio = vi.hoisted(() => vi.fn());
const mockCycle = vi.hoisted(() => vi.fn());
vi.mock("../../src/renderer/studio", () => ({
  useStudio: mockStudio,
  useOptionalStudio: mockStudio,
}));
vi.mock("../../src/renderer/cycle/store", () => ({
  useOptionalCycle: mockCycle,
}));
vi.mock("../../src/renderer/shell/ConversationPane", () => ({
  default: () => <section aria-label="Conversation">Conversation stub</section>,
}));
vi.mock("../../src/renderer/shell/LeftSidebar", () => ({
  default: () => <aside aria-label="Navigation">Navigation stub</aside>,
}));
vi.mock("../../src/renderer/settings/SettingsView", () => ({
  default: () => <dialog open aria-label="Settings" />,
}));

function LanguageToggle() {
  const { language, setLanguage } = useI18n();
  return (
    <button type="button" onClick={() => setLanguage(language === "en" ? "ru" : "en")}>
      Switch language
    </button>
  );
}

const sampleThread: StudioThread = {
  id: "t-tabs",
  title: "Inspect conversation tabs",
  folderId: "f1",
  updated: 1_700_000_000_000,
  running: false,
  completed: 2,
  total: 3,
  agents: [
    { name: "Design", status: "done" },
    { name: "Audit", status: "waiting" },
  ],
  messages: [
    { id: "m1", role: "user", text: "Check tabs" },
    { id: "m2", role: "tool", agent: "Audit", text: "vitest run", seconds: 4 },
    { id: "m3", role: "card", text: "Browser check", card: { title: "Layout card", html: "<script>alert(1)</script><p>hi</p>" } },
  ],
};

function makeStudio(overrides: Record<string, unknown> = {}) {
  return {
    threads: [sampleThread],
    thread: sampleThread,
    pinned: [],
    draft: "",
    setDraft: vi.fn(),
    submit: vi.fn(),
    stop: vi.fn(),
    sidebar: true,
    toggleSidebar: vi.fn(),
    tabs: ["diff", "review"] as TabId[],
    tab: "review" as TabId | null,
    openTab: vi.fn(),
    closeTab: vi.fn(),
    hidePane: vi.fn(),
    togglePane: vi.fn(),
    palette: false,
    setPalette: vi.fn(),
    settings: null,
    openSettings: vi.fn(),
    closeSettings: vi.fn(),
    approval: null,
    resolveApproval: vi.fn(),
    notice: null,
    clearNotice: vi.fn(),
    diffs: [{ path: "src/shell/ConversationTabsPanel.tsx", status: "modified" }],
    diffOrigin: "staging" as const,
    stagingId: "stage-15",
    rollbackId: "rb-15",
    folderId: "f1",
    folderName: "Workspace A",
    folders: [{ id: "f1", name: "Workspace A" }],
    native: false,
    info: { version: "0.1.8", platform: "linux", profile: "configured", cli: "/private/bin/cli", operations: ["private.op"] },
    model: "Local review",
    permissionMode: "ask" as const,
    resources: { tasksMax: 128, memoryMaxMib: 2048, cpuQuotaPercent: 100 },
    canBack: false,
    canForward: false,
    goBack: vi.fn(),
    goForward: vi.fn(),
    newThread: vi.fn(),
    selectThread: vi.fn(),
    pinThread: vi.fn(),
    requestStopThread: vi.fn(),
    selectFolder: vi.fn(),
    chooseFolder: vi.fn(),
    forgetFolder: vi.fn(),
    preview: vi.fn(),
    readStaging: vi.fn(),
    importPatch: vi.fn(),
    setStagingId: vi.fn(),
    requestApply: vi.fn(),
    requestRollback: vi.fn(),
    ...overrides,
  };
}

function setViewport(width: number) {
  Object.defineProperty(window, "innerWidth", { value: width, configurable: true });
  act(() => {
    window.dispatchEvent(new Event("resize"));
  });
}

beforeEach(() => {
  localStorage.clear();
  mockStudio.mockReturnValue(makeStudio());
  mockCycle.mockReturnValue(null);
  setViewport(1280);
});

afterEach(cleanup);

describe("S134-15 conversation inspection tabs", () => {
  it("renders all 8 tabs with EN/RU labels, ARIA wiring, and Arrow/Home/End keyboard navigation", () => {
    render(
      <LanguageProvider>
        <LanguageToggle />
        <ConversationTabsPanel
          snapshot={{
            files: ["src/a.ts"],
            commits: ["abc1234"],
            planner: ["Step 1"],
            terminal: ["pnpm typecheck"],
            browser: ["localhost:5173"],
            usage: ["1200 tokens"],
            project: ["Sqwidix"],
            tasklist: ["Verify ARIA"],
          }}
        />
      </LanguageProvider>,
    );

    const tablist = screen.getByRole("tablist", { name: "Conversation materials" });
    const tabs = within(tablist).getAllByRole("tab");
    expect(tabs).toHaveLength(CONVERSATION_TAB_KEYS.length);
    expect(tabs.map(el => el.textContent)).toEqual([
      "Files", "Commits", "Planner", "Terminal", "Browser", "Usage", "Project", "Tasklist",
    ]);

    const expectActive = (index: number) => {
      tabs.forEach((tab, i) => {
        expect(tab.getAttribute("aria-selected")).toBe(String(i === index));
        expect(tab.tabIndex).toBe(i === index ? 0 : -1);
      });
      const panel = screen.getByRole("tabpanel");
      expect(panel.getAttribute("aria-labelledby")).toBe(tabs[index]!.id);
      expect(tabs[index]!.getAttribute("aria-controls")).toBe(panel.id);
    };

    expectActive(0);
    expect(screen.getByRole("tabpanel").textContent).toContain("src/a.ts");

    tabs[0]!.focus();
    fireEvent.keyDown(tabs[0]!, { key: "ArrowLeft" });
    expectActive(7);
    expect(document.activeElement).toBe(tabs[7]);
    expect(screen.getByRole("tabpanel").textContent).toContain("Verify ARIA");

    fireEvent.keyDown(tabs[7]!, { key: "ArrowRight" });
    expectActive(0);
    expect(document.activeElement).toBe(tabs[0]);

    fireEvent.keyDown(tabs[0]!, { key: "End" });
    expectActive(7);
    expect(document.activeElement).toBe(tabs[7]);

    fireEvent.keyDown(tabs[7]!, { key: "Home" });
    expectActive(0);
    expect(document.activeElement).toBe(tabs[0]);

    fireEvent.click(screen.getByRole("button", { name: "Switch language" }));
    expect(within(screen.getByRole("tablist", { name: "Материалы разговора" })).getAllByRole("tab").map(el => el.textContent)).toEqual([
      "Файлы", "Коммиты", "План", "Терминал", "Браузер", "Расходы", "Проект", "Задачи",
    ]);
  });

  it("stays strictly read-only, renders markup literally as text, and ignores malformed or stale snapshots", () => {
    const literal = "<b>Только текст</b><script>alert(1)</script><img src=x onerror=alert(1)>";
    const { container, rerender } = render(
      <LanguageProvider>
        <ConversationTabsPanel
          initialTab="tasklist"
          snapshot={{
            files: {} as unknown,
            tasklist: [null, 42, "   ", literal],
          }}
        />
      </LanguageProvider>,
    );

    expect(container.querySelector("b, script, img, form, input, textarea, select, a[href]")).toBeNull();
    const panel = screen.getByRole("tabpanel");
    expect(panel.textContent).toBe(literal);

    fireEvent.click(screen.getByRole("tab", { name: "Files" }));
    expect(screen.getByRole("tabpanel").textContent).toBe("No data in this snapshot.");

    rerender(
      <LanguageProvider>
        <ConversationTabsPanel initialTab="tasklist" snapshot={null} />
      </LanguageProvider>,
    );
    expect(container.textContent).not.toContain(literal);
    expect(screen.getByRole("tabpanel").textContent).toBe("No data in this snapshot.");
  });

  it("integrates into RightTabbedPane without breaking existing inspector tabs or leaking private app info", async () => {
    const state = makeStudio({ tab: "review", tabs: ["diff", "review"] });
    mockStudio.mockReturnValue(state);
    mockCycle.mockReturnValue({
      activeCycle: {
        usage: { tokens_in: 420, tokens_out: 180, usd: 0.0125, tracked: true },
        stages: [{ id: "s1", index: 1, total: 2, title: "Render tabs", status: "done" }],
        steps: [{ step: 1, action: "typecheck", phase: "completed" }],
        findings: [{ finding_id: "f1", severity: "low", title: "Wrap long lines", reason: "ok", verified_location: true, source_role: "qa", status: "open" }],
        evidence: [{ check_id: "vitest", status: "pass", exit_code: 0, error_code: "" }],
        pendingPlan: { plan_id: "p1", summary: "Keep inspector read-only", files_planned: ["src/a.ts"] },
        rewindPoints: [{ id: "r1", labelEn: "Before tabs", labelRu: "До вкладок", step: 1, kind: "before_cycle" }],
      },
    });

    const { container } = render(
      <LanguageProvider>
        <ParticipantNotesProvider>
          <RightTabbedPane />
        </ParticipantNotesProvider>
      </LanguageProvider>,
    );

    expect(screen.getByRole("tablist", { name: "Inspector tabs" })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "Materials", selected: true })).toBeTruthy();
    const subTabs = within(await screen.findByRole("tablist", { name: "Conversation materials" }));
    expect(screen.getByText(/src\/shell\/ConversationTabsPanel\.tsx/)).toBeTruthy();

    fireEvent.click(subTabs.getByRole("tab", { name: "Commits" }));
    expect(screen.getByText(/Rollback point: rb-15/)).toBeTruthy();
    expect(screen.getByText(/Before tabs/)).toBeTruthy();

    fireEvent.click(subTabs.getByRole("tab", { name: "Terminal" }));
    expect(screen.getByText(/Audit · vitest run · 4s/)).toBeTruthy();

    fireEvent.click(subTabs.getByRole("tab", { name: "Browser" }));
    expect(screen.getByText(/Layout card — Browser check/)).toBeTruthy();
    expect(container.querySelector("script")).toBeNull();

    fireEvent.click(subTabs.getByRole("tab", { name: "Usage" }));
    expect(screen.getByText(/420 in \/ 180 out/)).toBeTruthy();

    fireEvent.click(subTabs.getByRole("tab", { name: "Project" }));
    expect(screen.getByText(/Workspace A/)).toBeTruthy();
    expect(container.textContent).not.toMatch(/private\.op|\/private\/bin\/cli/);
  });

  it("enforces bounded 30%-65% split with >=360px conversation and >=320px inspector on pointer and keyboard", () => {
    const state = makeStudio({ sidebar: false, tab: "review", tabs: ["review"] });
    mockStudio.mockReturnValue(state);
    render(
      <LanguageProvider>
        <StudioShell />
      </LanguageProvider>,
    );

    // At 1280px with sidebar collapsed (rail=42, gutters=24), splitArea=1214:
    // min = max(320, round(1214 * 0.30)) = 364; max = min(floor(1214 * 0.65), 1214 - 360) = 789
    const separator = screen.getByRole("separator", { name: "Inspector width" });
    expect(separator.getAttribute("aria-valuemin")).toBe("364");
    expect(separator.getAttribute("aria-valuemax")).toBe("789");
    expect(separator.getAttribute("aria-valuenow")).toBe("380");

    fireEvent.keyDown(separator, { key: "Home" });
    expect(separator.getAttribute("aria-valuenow")).toBe("364");
    fireEvent.keyDown(separator, { key: "ArrowLeft", shiftKey: true });
    expect(separator.getAttribute("aria-valuenow")).toBe("396");
    fireEvent.keyDown(separator, { key: "End" });
    expect(separator.getAttribute("aria-valuenow")).toBe("789");
    fireEvent.keyDown(separator, { key: "ArrowLeft" });
    expect(separator.getAttribute("aria-valuenow")).toBe("789");
    fireEvent.keyDown(separator, { key: "Enter" });
    expect(separator.getAttribute("aria-valuenow")).toBe("380");

    const capture = vi.fn();
    const release = vi.fn();
    Object.assign(separator, { setPointerCapture: capture, releasePointerCapture: release });
    fireEvent.pointerDown(separator, { pointerId: 3, isPrimary: true, button: 0, clientX: 800 });
    fireEvent.pointerMove(separator, { pointerId: 3, clientX: 700 });
    expect(separator.getAttribute("aria-valuenow")).toBe("480");
    fireEvent.pointerUp(separator, { pointerId: 3 });
    expect(capture).toHaveBeenCalledWith(3);
    expect(release).toHaveBeenCalledWith(3);
  });

  it.each([320, 360, 390])("renders compact overlay cleanly on narrow %ipx viewport without crashing", width => {
    setViewport(width);
    mockStudio.mockReturnValue(makeStudio({ tab: "review", tabs: ["review"] }));
    render(
      <LanguageProvider>
        <StudioShell />
      </LanguageProvider>,
    );

    const dialog = screen.getByRole("dialog", { name: "Inspector" });
    expect(within(dialog).getByRole("tablist", { name: "Conversation materials" })).toBeTruthy();
    expect(screen.queryByRole("separator")).toBeNull();
  });
});
