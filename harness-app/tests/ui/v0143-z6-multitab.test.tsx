// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import CheckpointRail from "../../src/renderer/shell/CheckpointRail";
import { buildCheckpoints } from "../../src/renderer/shell/checkpoints";
import ConversationPane from "../../src/renderer/shell/ConversationPane";
import FileClaimBadge from "../../src/renderer/shell/FileClaimBadge";
import { foreignClaims, type FileClaimInfo } from "../../src/renderer/shell/fileClaims";
import type { useStudio } from "../../src/renderer/studio";
import type { StudioMessage } from "../../src/renderer/studio/types";

const { readStudio } = vi.hoisted(() => ({ readStudio: vi.fn() }));
vi.mock("../../src/renderer/studio", () => ({ useStudio: readStudio }));

type LocalThread = NonNullable<ReturnType<typeof useStudio>["thread"]>;

function makeThread(overrides: Partial<LocalThread> = {}): LocalThread {
  return {
    id: "tab-1",
    title: "Multi-tab task",
    folderId: null,
    updated: 0,
    running: false,
    messages: [],
    agents: [],
    completed: 0,
    total: 0,
    ...overrides,
  };
}

function makeStudio(thread: LocalThread | null = null) {
  return {
    thread,
    threads: thread ? [thread] : [],
    draft: "",
    setDraft: vi.fn(),
    submit: vi.fn(),
    stop: vi.fn(),
    openTab: vi.fn(),
    approval: null as ReturnType<typeof useStudio>["approval"],
    resolveApproval: vi.fn(),
    diffs: [] as ReturnType<typeof useStudio>["diffs"],
    rollbackId: null as string | null,
    requestRollback: vi.fn(),
    preview: vi.fn(),
    chooseFolder: vi.fn(),
    folderName: "Workspace",
    openSettings: vi.fn(),
    models: ["Studio"],
    model: "Studio",
    setModel: vi.fn(),
    permissionMode: "ask" as const,
    theme: "zai-dark",
    tab: null,
    togglePane: vi.fn(),
    openExample: vi.fn(),
    diffOrigin: "example" as ReturnType<typeof useStudio>["diffOrigin"],
  };
}

let studioState = makeStudio();

beforeEach(() => {
  localStorage.clear();
  studioState = makeStudio();
  readStudio.mockImplementation(() => studioState);
});

afterEach(() => {
  cleanup();
});

describe("H08-S08-05: Advisory file claims UI", () => {
  const sampleClaims: FileClaimInfo[] = [
    { path: "src/app.ts", workerId: "worker-a", tabId: "tab-1" },
    { path: "src/api.ts", workerId: "worker-b", tabId: "tab-2" },
    { path: "src/db.ts", workerId: "worker-c", tabId: "tab-3" },
  ];

  it("filters out claims from the current tab", () => {
    const foreign = foreignClaims(sampleClaims, "tab-1");
    expect(foreign.map(c => c.path)).toEqual(["src/api.ts", "src/db.ts"]);
    expect(foreignClaims(undefined, "tab-1")).toEqual([]);
  });

  it("renders nothing when only the current tab holds claims", () => {
    const { container } = render(
      <FileClaimBadge claims={[{ path: "src/app.ts", workerId: "worker-a", tabId: "tab-1" }]} tabId="tab-1" />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("renders soft advisory warning badge for foreign tab claims", () => {
    render(<FileClaimBadge claims={sampleClaims} tabId="tab-1" />);
    const badge = screen.getByRole("status");
    expect(badge.className).toContain("hc-claim-badge");
    expect(badge.textContent).toContain("2");
    expect(badge.getAttribute("title")).toContain("src/api.ts — worker-b");
    expect(badge.getAttribute("title")).toContain("src/db.ts — worker-c");
    expect(badge.getAttribute("aria-label")).toContain("2 file(s) claimed by another tab");
  });

  it("surfaces lazy-loaded FileClaimBadge in ConversationPane header", async () => {
    studioState = makeStudio(makeThread({ id: "tab-1" }));
    render(<ConversationPane claims={sampleClaims} />);
    await waitFor(() => {
      const badge = document.querySelector(".hc-claim-badge");
      expect(badge).not.toBeNull();
      expect(badge?.textContent).toContain("2");
    });
  });
});

describe("H08-S08-06: Checkpoint rail & read-only preview", () => {
  const messages: StudioMessage[] = [
    { id: "m1", role: "user", text: "Read the config" },
    { id: "m2", role: "tool", text: "Read config.json" },
    { id: "m3", role: "assistant", text: "Config looks fine." },
    { id: "m4", role: "user", text: "Patch the bug" },
    { id: "m5", role: "tool", text: "Edited src/bug.ts" },
    { id: "m6", role: "assistant", text: "Patched." },
    { id: "m7", role: "user", text: "Run final checks" },
    { id: "m8", role: "tool", text: "Running tests" },
  ];

  it("classifies steps into readonly, edits, active, and rolledback", () => {
    const live = buildCheckpoints(messages, { running: true });
    expect(live.map(c => c.status)).toEqual(["readonly", "edits", "active"]);
    expect(live[0]).toMatchObject({ start: 0, end: 2, messageId: "m1" });
    expect(live[1]).toMatchObject({ start: 3, end: 5, messageId: "m4" });
    expect(live[2]).toMatchObject({ start: 6, end: 7, messageId: "m7" });

    const rolled = buildCheckpoints(messages, { running: false, rolledBackAfterId: "m4" });
    expect(rolled.map(c => c.status)).toEqual(["readonly", "edits", "rolledback"]);
  });

  it("renders colored status dots and toggles preview selection", () => {
    const onPreview = vi.fn();
    const { rerender } = render(
      <CheckpointRail messages={messages} running={true} previewIndex={null} onPreview={onPreview} />,
    );
    const nav = screen.getByRole("navigation", { name: "Checkpoint rail" });
    const dots = within(nav).getAllByRole("button");
    expect(dots).toHaveLength(3);
    expect(dots.map(d => d.getAttribute("data-status"))).toEqual(["readonly", "edits", "active"]);
    expect(dots.every(d => d.getAttribute("aria-pressed") === "false")).toBe(true);

    fireEvent.click(dots[0]!);
    expect(onPreview).toHaveBeenCalledWith(0);

    rerender(<CheckpointRail messages={messages} running={true} previewIndex={0} onPreview={onPreview} />);
    const exitBtn = screen.getByRole("button", { name: "Back to live" });
    expect(dots[0]!.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(exitBtn);
    expect(onPreview).toHaveBeenLastCalledWith(null);
  });

  it("lazy-loads CheckpointRail in ConversationPane and dims subsequent messages during preview", async () => {
    studioState = makeStudio(makeThread({ id: "tab-1", messages, running: false }));
    render(<ConversationPane />);

    const nav = await waitFor(() => screen.getByRole("navigation", { name: "Checkpoint rail" }));
    const dots = within(nav).getAllByRole("button");
    expect(dots).toHaveLength(3);

    const rows = () => Array.from(document.querySelectorAll(".hc-messages > *"));
    expect(rows()).toHaveLength(8);
    expect(rows().every(r => !r.classList.contains("hc-dim"))).toBe(true);

    // Click first checkpoint (indices 0..2): rows 3..7 must be dimmed
    fireEvent.click(dots[0]!);
    await waitFor(() => {
      const current = rows();
      expect(current.slice(0, 3).every(r => !r.classList.contains("hc-dim"))).toBe(true);
      expect(current.slice(3).every(r => r.classList.contains("hc-dim"))).toBe(true);
    });

    // Click "Back to live" to restore full visibility
    fireEvent.click(screen.getByRole("button", { name: "Back to live" }));
    await waitFor(() => {
      expect(rows().every(r => !r.classList.contains("hc-dim"))).toBe(true);
    });
  });
});
