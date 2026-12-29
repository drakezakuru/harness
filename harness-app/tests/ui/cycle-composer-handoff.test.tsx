// @vitest-environment jsdom
import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { StudioProvider, useStudio } from "../../src/renderer/studio";
import {
  CycleProvider,
  previewFolderToken,
  useCycle,
  type CycleContextValue,
  type FollowupHandoffClaim,
} from "../../src/renderer/cycle/store";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import FollowupBanner from "../../src/renderer/cycle/components/FollowupBanner";
import Composer from "../../src/renderer/shell/Composer";
import type { DesktopApiLike } from "../../src/renderer/api/client";
import type { RpcRequest, RpcResponse } from "../../src/shared/ipc";

const folderA = { id: "00000000-0000-4000-8000-000000000011", name: "Folder A" };
const folderB = { id: "00000000-0000-4000-8000-000000000012", name: "Folder B" };
const tokenA = "sha256:handofftoken01";
const queueKey = `${tokenA}:default`;

type CycleApi = { current: CycleContextValue | null };
type StudioApi = { current: ReturnType<typeof useStudio> | null };
type ComposerToggle = { current: ((visible: boolean) => void) | null };

function CycleProbe({ api }: { api: CycleApi }) {
  api.current = useCycle();
  return null;
}

function StudioProbe({ api }: { api: StudioApi }) {
  api.current = useStudio();
  return null;
}

function StudioBackedCycle({
  transport,
  cycleApi,
  composerToggle,
  banner,
  initialComposerVisible,
}: {
  transport: FakeCycleTransport;
  cycleApi: CycleApi;
  composerToggle: ComposerToggle;
  banner?: { folderToken: string; threadId?: string };
  initialComposerVisible: boolean;
}) {
  const studio = useStudio();
  const [composerVisible, setComposerVisible] = useState(initialComposerVisible);
  composerToggle.current = setComposerVisible;
  const liveThreadId = studio.thread?.id ?? "default";
  const bannerThreadId = banner?.threadId ?? liveThreadId;
  return (
    <CycleProvider fakeTransport={transport} initialEngineMode="fake" folderId={studio.folderId}>
      <CycleProbe api={cycleApi} />
      {banner && <FollowupBanner folderToken={banner.folderToken} threadId={bannerThreadId} />}
      {composerVisible && <Composer />}
    </CycleProvider>
  );
}

function desktopWithFolders(folders = [folderA, folderB]): DesktopApiLike {
  return {
    async rpc(request: RpcRequest): Promise<RpcResponse> {
      switch (request.type) {
        case "app.info":
          return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [] } };
        case "folder.list":
          return { ok: true, data: folders };
        default:
          throw new Error(`Unexpected rpc ${request.type}`);
      }
    },
    onEvent() {
      return () => {};
    },
  };
}

function startTerminalRun(
  transport: FakeCycleTransport,
  options: { cycleId?: string; folderId?: string; folderToken?: string } = {},
) {
  const cycleId = options.cycleId ?? "c-handoff";
  const folderId = options.folderId ?? "local-preview";
  const folderToken = options.folderToken ?? tokenA;
  transport.startCycle({
    cycleId,
    folderId,
    folderToken,
    folderName: "Handoff folder",
    launch: {
      text: "Primary run",
      approval: "careful",
      phase: "build",
      budget: { seconds: 600, steps: 12 },
      project: folderId,
    },
  });
  return transport.complete(cycleId);
}

function mountHarness(options: {
  transport: FakeCycleTransport;
  banner?: { folderToken: string; threadId?: string };
  showComposer?: boolean;
  desktop?: DesktopApiLike;
  language?: "en" | "ru";
}) {
  if (options.language) window.localStorage.setItem("harness.studio.language.v1", options.language);
  const cycleApi: CycleApi = { current: null };
  const studioApi: StudioApi = { current: null };
  const composerToggle: ComposerToggle = { current: null };
  const view = render(
    <LanguageProvider>
      <StudioProvider desktop={options.desktop}>
        <StudioProbe api={studioApi} />
        <StudioBackedCycle
          transport={options.transport}
          cycleApi={cycleApi}
          composerToggle={composerToggle}
          banner={options.banner}
          initialComposerVisible={options.showComposer !== false}
        />
      </StudioProvider>
    </LanguageProvider>,
  );
  return {
    cycleApi: () => cycleApi.current!,
    studioApi: () => studioApi.current!,
    setComposerVisible: (visible: boolean) => composerToggle.current?.(visible),
    view,
  };
}

beforeEach(() => {
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
});

describe("Composer follow-up claim receipt", () => {
  it("preserves an authored draft below a newline delimiter and removes the exact row only after the receipt", async () => {
    const transport = new FakeCycleTransport();
    const runBefore = startTerminalRun(transport);
    const start = vi.spyOn(transport, "startCycle");
    const steer = vi.spyOn(transport, "steer");
    const updateLimits = vi.spyOn(transport, "updateLimits");
    const stop = vi.spyOn(transport, "stop");
    const harness = mountHarness({ transport, banner: { folderToken: tokenA } });
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    const draft = "keep me — ✓";
    const goal = "queued goal 🦑 / цель";
    fireEvent.change(input, { target: { value: draft } });
    act(() => { expect(harness.cycleApi().enqueueFollowup(tokenA, "default", goal)).toBe(true); });
    expect(screen.getByRole("button", { name: "Queued follow-ups (1)" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    await waitFor(() => expect(input.value).toBe(`${draft}\n\n${goal}`));
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items).toEqual([]);
    const persisted = JSON.parse(window.localStorage.getItem("sqwidix:followup_queue_v1") ?? "{}") as {
      items?: Record<string, unknown[]>;
    };
    expect(persisted.items?.[queueKey] ?? []).toEqual([]);
    expect(input.value.split(goal)).toHaveLength(2);
    expect(start).not.toHaveBeenCalled();
    expect(steer).not.toHaveBeenCalled();
    expect(updateLimits).not.toHaveBeenCalled();
    expect(stop).not.toHaveBeenCalled();
    expect(transport.listAll()[0]).toEqual(runBefore);
  });

  it("places the goal exactly when the authored draft is empty", async () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport);
    const harness = mountHarness({ transport, banner: { folderToken: tokenA } });
    act(() => { expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "Only goal")).toBe(true); });
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    await waitFor(() => expect(input.value).toBe("Only goal"));
    expect(harness.cycleApi().followupsFor(tokenA, "default").items).toEqual([]);
  });

  it("uses the same preview folder token fallback as CyclePanel when no cycle run is active", async () => {
    const transport = new FakeCycleTransport();
    const previewScope = previewFolderToken("local-preview");
    const harness = mountHarness({ transport, banner: { folderToken: previewScope } });
    act(() => { expect(harness.cycleApi().enqueueFollowup(previewScope, "default", "Preview goal")).toBe(true); });
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    await waitFor(() => expect(input.value).toBe("Preview goal"));
    expect(harness.cycleApi().followupsFor(previewScope, "default").items).toEqual([]);
  });

  it("keeps the row and draft when no composer endpoint is mounted", () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport);
    const harness = mountHarness({ transport, banner: { folderToken: tokenA }, showComposer: false });
    act(() => {
      expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "queued goal")).toBe(true);
      harness.studioApi().setDraft("keep me");
    });
    const persisted = window.localStorage.getItem("sqwidix:followup_queue_v1");
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["queued goal"]);
    expect(harness.studioApi().draft).toBe("keep me");
    expect(window.localStorage.getItem("sqwidix:followup_queue_v1")).toBe(persisted);
  });

  it("never lets a wrong folder, token, or thread target consume a claim or touch its draft", async () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport, { folderId: folderA.id });
    const harness = mountHarness({
      transport,
      desktop: desktopWithFolders([folderA, folderB]),
      banner: { folderToken: "sha256:other", threadId: "other-thread" },
    });
    await waitFor(() => expect(harness.studioApi().folderId).toBe(folderA.id));
    await act(async () => {});
    act(() => {
      expect(harness.cycleApi().enqueueFollowup("sha256:other", "other-thread", "Wrong target goal")).toBe(true);
      harness.studioApi().setDraft("keep me");
    });
    const persisted = window.localStorage.getItem("sqwidix:followup_queue_v1");
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor("sha256:other", "other-thread").items.map(item => item.goal)).toEqual(["Wrong target goal"]);
    expect(harness.studioApi().draft).toBe("keep me");
    expect(window.localStorage.getItem("sqwidix:followup_queue_v1")).toBe(persisted);
    act(() => { expect(harness.cycleApi().claimNextFollowup(tokenA, "default")).toBeNull(); });
    expect(harness.cycleApi().followupsFor("sha256:other", "other-thread").items.map(item => item.goal)).toEqual(["Wrong target goal"]);
    expect(harness.studioApi().draft).toBe("keep me");
  });

  it("releases a pending claim without touching the queue or draft when the folder changes before receipt", async () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport, { folderId: folderA.id });
    const harness = mountHarness({
      transport,
      desktop: desktopWithFolders([folderA, folderB]),
      banner: { folderToken: tokenA },
    });
    await waitFor(() => expect(harness.studioApi().folderId).toBe(folderA.id));
    await act(async () => {});
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    fireEvent.change(input, { target: { value: "keep me" } });
    act(() => { expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "queued goal")).toBe(true); });
    let claim: FollowupHandoffClaim | null = null;
    act(() => {
      claim = harness.cycleApi().claimNextFollowup(tokenA, "default");
      expect(claim).not.toBeNull();
      expect(harness.cycleApi().followupHandoff?.claimId).toBe(claim!.claimId);
      harness.studioApi().selectFolder(folderB.id);
    });
    await waitFor(() => expect(harness.studioApi().folderId).toBe(folderB.id));
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["queued goal"]);
    expect(harness.studioApi().draft).toBe("");
    expect(harness.studioApi().thread).toBeNull();
    act(() => { harness.studioApi().selectFolder(folderA.id); });
    await waitFor(() => expect(harness.studioApi().folderId).toBe(folderA.id));
    expect(harness.studioApi().draft).toBe("keep me");
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["queued goal"]);
    expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" }).value).toBe("keep me");
  });

  it("releases a pending claim without touching the queue or draft when the thread changes before receipt", () => {
    window.localStorage.setItem("sqwidix:conversations_v1", JSON.stringify({
      stored: [{
        id: "thread-b",
        title: { en: "Thread B", ru: "Thread B" },
        folderId: null,
        updated: 1,
        running: false,
        messages: [],
        agents: [],
        completed: 0,
        total: 0,
      }],
      pinned: [],
      drafts: { "empty:local": "keep me" },
      model: "Local review",
    }));
    const transport = new FakeCycleTransport();
    startTerminalRun(transport);
    const harness = mountHarness({ transport, banner: { folderToken: tokenA } });
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    expect(input.value).toBe("keep me");
    act(() => { expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "queued goal")).toBe(true); });
    let claim: FollowupHandoffClaim | null = null;
    act(() => {
      claim = harness.cycleApi().claimNextFollowup(tokenA, "default");
      expect(claim).not.toBeNull();
      harness.studioApi().selectThread("thread-b");
    });
    expect(harness.studioApi().thread?.id).toBe("thread-b");
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["queued goal"]);
    expect(harness.studioApi().draft).toBe("");
    expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" }).value).toBe("");
    act(() => { harness.studioApi().newThread(); });
    expect(harness.studioApi().thread).toBeNull();
    expect(harness.studioApi().draft).toBe("keep me");
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["queued goal"]);
    expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" }).value).toBe("keep me");
  });

  it("releases a pending claim on composer unmount and does not restore stale callbacks after remount", () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport);
    const harness = mountHarness({ transport, banner: { folderToken: tokenA } });
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    fireEvent.change(input, { target: { value: "keep me" } });
    act(() => { expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "queued goal")).toBe(true); });
    let claim: FollowupHandoffClaim | null = null;
    act(() => {
      claim = harness.cycleApi().claimNextFollowup(tokenA, "default");
      expect(claim).not.toBeNull();
      harness.setComposerVisible(false);
    });
    expect(screen.queryByRole("textbox", { name: "Message" })).toBeNull();
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["queued goal"]);
    expect(harness.studioApi().draft).toBe("keep me");
    const staleClaim = claim!;
    expect(harness.cycleApi().completeFollowupHandoff(staleClaim.claimId, staleClaim.target)).toBeNull();
    act(() => { harness.setComposerVisible(true); });
    expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" }).value).toBe("keep me");
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["queued goal"]);
    expect(harness.cycleApi().completeFollowupHandoff(staleClaim.claimId, staleClaim.target)).toBeNull();
  });

  it("denies receipts for rows edited or cancelled while claimed without losing the current draft", () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport);
    const harness = mountHarness({ transport, banner: { folderToken: tokenA } });
    fireEvent.change(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" }), { target: { value: "keep me" } });
    act(() => {
      expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "Goal edited")).toBe(true);
      expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "Goal cancelled")).toBe(true);
    });
    const [firstItem] = harness.cycleApi().followupsFor(tokenA, "default").items;
    let editClaim: FollowupHandoffClaim | null = null;
    act(() => {
      editClaim = harness.cycleApi().claimNextFollowup(tokenA, "default");
      expect(editClaim).not.toBeNull();
      expect(harness.cycleApi().editFollowup(tokenA, "default", firstItem!.id, "Goal edited now", "Goal edited")).toBe(true);
    });
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["Goal edited now", "Goal cancelled"]);
    expect(harness.studioApi().draft).toBe("keep me");
    expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" }).value).toBe("keep me");

    const [nextItem] = harness.cycleApi().followupsFor(tokenA, "default").items;
    let cancelClaim: FollowupHandoffClaim | null = null;
    act(() => {
      cancelClaim = harness.cycleApi().claimNextFollowup(tokenA, "default");
      expect(cancelClaim?.item.id).toBe(nextItem!.id);
      expect(harness.cycleApi().cancelFollowup(tokenA, "default", nextItem!.id)).toBe(true);
    });
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["Goal cancelled"]);
    expect(harness.studioApi().draft).toBe("keep me");
    expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" }).value).toBe("keep me");
  });

  it("does not claim twice or pop a second row when Next is clicked twice, and keeps the receipt single-use", async () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport);
    const harness = mountHarness({ transport, banner: { folderToken: tokenA } });
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    fireEvent.change(input, { target: { value: "keep me" } });
    act(() => {
      expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "Goal A")).toBe(true);
      expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "Goal B")).toBe(true);
    });
    const next = screen.getByRole<HTMLButtonElement>("button", { name: "Next in composer" });
    act(() => {
      next.click();
      next.click();
    });
    await waitFor(() => expect(input.value).toBe("keep me\n\nGoal A"));
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["Goal B"]);
    expect(input.value.split("Goal A")).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    await waitFor(() => expect(input.value).toBe("keep me\n\nGoal A\n\nGoal B"));
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(harness.cycleApi().followupsFor(tokenA, "default").items).toEqual([]);
  });

  it("refuses a merged draft over 20,000 characters without truncating or consuming the row", async () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport);
    const harness = mountHarness({ transport, banner: { folderToken: tokenA } });
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    const draft = "k".repeat(19_995);
    fireEvent.change(input, { target: { value: draft } });
    act(() => { expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "queued")).toBe(true); });
    const persisted = window.localStorage.getItem("sqwidix:followup_queue_v1");
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    await waitFor(() => expect(screen.getByRole("alert").getAttribute("data-error-code")).toBe("followup_composer_limit"));
    expect(input.value).toBe(draft);
    expect(screen.getByRole("alert").textContent).not.toContain(draft);
    expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["queued"]);
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(window.localStorage.getItem("sqwidix:followup_queue_v1")).toBe(persisted);
  });

  it("refuses a queued goal over the byte limit without silent truncation and preserves draft and queue", async () => {
    const transport = new FakeCycleTransport();
    startTerminalRun(transport);
    const overGoal = "🦑".repeat(5_001);
    window.localStorage.setItem("sqwidix:followup_queue_v1", JSON.stringify({
      items: { [queueKey]: [{ id: "q-over", goal: overGoal, createdAt: 123 }] },
      frozen: {},
    }));
    const harness = mountHarness({ transport, banner: { folderToken: tokenA } });
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message" });
    fireEvent.change(input, { target: { value: "keep me" } });
    const persisted = window.localStorage.getItem("sqwidix:followup_queue_v1");
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    await waitFor(() => expect(screen.getByRole("alert").getAttribute("data-error-code")).toBe("followup_queue_limit"));
    expect(input.value).toBe("keep me");
    expect(screen.getByRole("alert").textContent).not.toContain(overGoal);
    expect(harness.cycleApi().followupsFor(tokenA, "default").items[0]?.goal).toBe(overGoal);
    expect(harness.cycleApi().followupHandoff).toBeNull();
    expect(window.localStorage.getItem("sqwidix:followup_queue_v1")).toBe(persisted);
  });

  it.each(["en", "ru"] as const)("inline editor guard (%s) keeps the inline draft visible, disables Next with accessible feedback, and only hands off the committed goal", async (language) => {
    const labels = language === "ru"
      ? {
          next: "Следующий в поле ввода",
          edit: "Изменить задачу",
          discard: "Отменить редактирование",
          editor: "Текст задачи в очереди",
          message: "Сообщение",
          expand: "В очереди (1)",
          alert: /Завершите или отмените редактирование/,
        }
      : {
          next: "Next in composer",
          edit: "Edit follow-up",
          discard: "Discard editing",
          editor: "Queued follow-up text",
          message: "Message",
          expand: "Queued follow-ups (1)",
          alert: /Finish or discard the queued follow-up edit/,
        };

    const transport = new FakeCycleTransport();
      startTerminalRun(transport);
      const start = vi.spyOn(transport, "startCycle");
      const steer = vi.spyOn(transport, "steer");
      const updateLimits = vi.spyOn(transport, "updateLimits");
      const harness = mountHarness({ transport, banner: { folderToken: tokenA }, language });
      const input = screen.getByRole<HTMLTextAreaElement>("textbox", { name: labels.message });
      fireEvent.change(input, { target: { value: "keep me" } });
      act(() => { expect(harness.cycleApi().enqueueFollowup(tokenA, "default", "First queued")).toBe(true); });
      fireEvent.click(screen.getByRole("button", { name: labels.expand }));
      fireEvent.click(screen.getByRole("button", { name: labels.edit }));
      const editor = screen.getByRole<HTMLTextAreaElement>("textbox", { name: labels.editor });
      expect(editor.value).toBe("First queued");
      fireEvent.change(editor, { target: { value: "Local authored edit" } });
      expect(editor.value).toBe("Local authored edit");
      const next = screen.getByRole<HTMLButtonElement>("button", { name: labels.next });
      expect(next.disabled).toBe(true);
      expect(screen.getByRole("alert").textContent).toMatch(labels.alert);
      expect(screen.getByRole("alert").textContent).not.toContain("Local authored edit");
      fireEvent.click(next);
      expect(harness.cycleApi().followupHandoff).toBeNull();
      expect(editor.value).toBe("Local authored edit");
      expect(harness.cycleApi().followupsFor(tokenA, "default").items.map(item => item.goal)).toEqual(["First queued"]);
      fireEvent.click(screen.getByRole("button", { name: labels.discard }));
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.queryByRole("textbox", { name: labels.editor })).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: labels.next }));
      await waitFor(() => expect(input.value).toBe("keep me\n\nFirst queued"));
      expect(harness.cycleApi().followupsFor(tokenA, "default").items).toEqual([]);
      expect(start).not.toHaveBeenCalled();
      expect(steer).not.toHaveBeenCalled();
      expect(updateLimits).not.toHaveBeenCalled();
  });
});
