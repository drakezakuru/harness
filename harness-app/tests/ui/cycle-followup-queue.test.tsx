// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import {
  CycleProvider,
  useCycle,
  type CycleContextValue,
  type FollowupHandoffClaim,
  type FollowupHandoffReceipt,
} from "../../src/renderer/cycle/store";
import FollowupBanner from "../../src/renderer/cycle/components/FollowupBanner";

afterEach(() => {
  cleanup();
  window.localStorage.clear();
});

function QueueHarness({ folderToken, threadId }: { folderToken: string; threadId: string }) {
  const { enqueueFollowup } = useCycle();
  return (
    <div>
      <button type="button" onClick={() => enqueueFollowup(folderToken, threadId, "Follow-up task")}>
        Enqueue
      </button>
      <FollowupBanner folderToken={folderToken} threadId={threadId} />
    </div>
  );
}

type ApiRef = { current: CycleContextValue | null };

function ApiProbe({ api }: { api: ApiRef }) {
  api.current = useCycle();
  return null;
}

function runningTransport() {
  const transport = new FakeCycleTransport();
  transport.startCycle({
    cycleId: "c-edit",
    folderId: "f-edit",
    folderToken: "sha256:edit",
    folderName: "edit-repo",
    launch: {
      text: "Primary run",
      approval: "careful",
      phase: "build",
      budget: { seconds: 600, steps: 12 },
      project: "f-edit",
    },
  });
  return transport;
}

function renderQueue(transport: FakeCycleTransport, language?: "en" | "ru") {
  if (language) window.localStorage.setItem("harness.studio.language.v1", language);
  const api: ApiRef = { current: null };
  const view = render(
    <LanguageProvider>
      <CycleProvider fakeTransport={transport} initialEngineMode="fake">
        <ApiProbe api={api} />
        <FollowupBanner folderToken="sha256:edit" threadId="thr-edit" />
      </CycleProvider>
    </LanguageProvider>,
  );
  return { api: () => api.current!, view };
}

describe("Followup queue", () => {
  it("caps at 10 per (folderToken, threadId), freezes on stop/budget_exceeded, and persists across reload", async () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-fu",
      folderId: "f-fu",
      folderToken: "sha256:fu123",
      folderName: "fu-repo",
      launch: { text: "Primary run", approval: "careful", phase: "build", project: null },
    });

    const firstMount = render(
      <LanguageProvider>
        <CycleProvider fakeTransport={transport} initialEngineMode="fake">
          <QueueHarness folderToken="sha256:fu123" threadId="thr-1" />
        </CycleProvider>
      </LanguageProvider>,
    );

    const addBtn = screen.getByRole("button", { name: "Enqueue" });
    for (let i = 0; i < 12; i++) fireEvent.click(addBtn);
    expect(screen.getByRole("button", { name: "Queued follow-ups (10)" })).toBeTruthy();

    // Freeze on stop
    transport.stop("c-fu", "graceful");
    await waitFor(() => expect(screen.getByTestId("followup-frozen-badge")).toBeTruthy());

    // Remount reloads frozen state and items from localStorage
    firstMount.unmount();
    render(
      <LanguageProvider>
        <CycleProvider initialEngineMode="fake">
          <QueueHarness folderToken="sha256:fu123" threadId="thr-1" />
        </CycleProvider>
      </LanguageProvider>,
    );
    expect(screen.getByRole("button", { name: "Queued follow-ups (10)" })).toBeTruthy();
    expect(screen.getByTestId("followup-frozen-badge")).toBeTruthy();
  });

  it("edits and cancels only the chosen pending rows without starting, steering, or changing the active run", async () => {
    const transport = runningTransport();
    const start = vi.spyOn(transport, "startCycle");
    const steer = vi.spyOn(transport, "steer");
    const updateLimits = vi.spyOn(transport, "updateLimits");
    const runningBefore = transport.listAll()[0];
    expect(runningBefore).toMatchObject({
      goal: "Primary run",
      state: "running",
      permission: "ask",
      approval: "careful",
      phase: "build",
      budget: { seconds: 600, steps: 12 },
    });
    const { api } = renderQueue(transport);

    act(() => {
      expect(api().enqueueFollowup("sha256:edit", "thr-edit", "Goal A")).toBe(true);
      expect(api().enqueueFollowup("sha256:edit", "thr-edit", "Goal B")).toBe(true);
    });
    const [a, b] = api().followupsFor("sha256:edit", "thr-edit").items;
    fireEvent.click(screen.getByRole("button", { name: "Queued follow-ups (2)" }));

    fireEvent.click(screen.getAllByRole("button", { name: "Edit follow-up" })[0]!);
    fireEvent.change(screen.getByRole("textbox", { name: "Queued follow-up text" }), {
      target: { value: "  Goal A — edited ✓ / изменено  " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save edit" }));

    let queued = api().followupsFor("sha256:edit", "thr-edit");
    expect(queued.items.map(item => item.id)).toEqual([a!.id, b!.id]);
    expect(queued.items[0]).toEqual({ ...a, goal: "Goal A — edited ✓ / изменено" });
    expect(queued.items[1]).toEqual(b);
    expect(api().followupHandoff).toBeNull();
    expect(transport.listAll()[0]).toEqual(runningBefore);

    fireEvent.click(screen.getAllByRole("button", { name: "Cancel follow-up" })[1]!);
    queued = api().followupsFor("sha256:edit", "thr-edit");
    expect(queued.items.map(item => item.id)).toEqual([a!.id]);
    expect(queued.items[0]!.goal).toBe("Goal A — edited ✓ / изменено");
    expect(api().followupHandoff).toBeNull();
    expect(start).not.toHaveBeenCalled();
    expect(steer).not.toHaveBeenCalled();
    expect(updateLimits).not.toHaveBeenCalled();
    expect(transport.listAll()[0]).toEqual(runningBefore);

    // Only the explicit Next action creates a claim; it never pops, auto-submits or touches the run.
    act(() => { transport.complete("c-edit"); });
    await waitFor(() => expect(screen.getByRole("button", { name: "Next in composer" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    expect(api().followupHandoff).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal A — edited ✓ / изменено"]);

    const target = { folderId: null, folderToken: "sha256:edit", threadId: "thr-edit" };
    let cleanupEndpoint: () => void = () => {};
    act(() => { cleanupEndpoint = api().registerComposerEndpoint(target); });
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    let claim: FollowupHandoffClaim | null = null;
    act(() => { claim = api().followupHandoff; });
    expect(claim).toMatchObject({ item: { goal: "Goal A — edited ✓ / изменено" }, target });
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal A — edited ✓ / изменено"]);
    let receipt: FollowupHandoffReceipt | null = null;
    act(() => { receipt = api().completeFollowupHandoff(claim!.claimId, target); });
    expect(receipt).toMatchObject({ claimId: claim!.claimId, item: claim!.item, target });
    expect(api().followupHandoff).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual([]);
    cleanupEndpoint();
    expect(start).toHaveBeenCalledTimes(0);
    expect(steer).not.toHaveBeenCalled();
    expect(updateLimits).not.toHaveBeenCalled();
    expect(transport.listAll()[0]).toMatchObject({
      permission: "ask",
      approval: "careful",
      phase: "build",
      budget: { seconds: 600, steps: 12 },
    });
  });

  it("rejects wrong-scope, stale, blank, NUL, and over-limit edits without disturbing queue order", () => {
    const transport = runningTransport();
    const { api } = renderQueue(transport);
    act(() => {
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal A");
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal B");
    });
    const before = api().followupsFor("sha256:edit", "thr-edit").items;
    const [a] = before;

    expect(api().editFollowup("sha256:other", "thr-edit", a!.id, "Wrong folder", "Goal A")).toBe(false);
    expect(api().editFollowup("sha256:edit", "thr-other", a!.id, "Wrong thread", "Goal A")).toBe(false);
    expect(api().editFollowup("sha256:edit", "thr-edit", "missing", "Unknown", "Goal A")).toBe(false);
    expect(api().editFollowup("sha256:edit", "thr-edit", a!.id, "Stale", "Some older text")).toBe(false);
    expect(api().editFollowup("sha256:edit", "thr-edit", a!.id, "   ", "Goal A")).toBe(false);
    expect(api().editFollowup("sha256:edit", "thr-edit", a!.id, "bad\0goal", "Goal A")).toBe(false);
    expect(api().editFollowup("sha256:edit", "thr-edit", a!.id, "x".repeat(20_001), "Goal A")).toBe(false);
    expect(api().editFollowup("sha256:edit", "thr-edit", a!.id, "🦑".repeat(5_001), "Goal A")).toBe(false);
    expect(api().cancelFollowup("sha256:other", "thr-edit", a!.id)).toBe(false);
    expect(api().cancelFollowup("sha256:edit", "thr-other", a!.id)).toBe(false);
    expect(api().cancelFollowup("sha256:edit", "thr-edit", "missing")).toBe(false);
    expect(api().enqueueFollowup("sha256:edit", "thr-edit", "x".repeat(20_001))).toBe(false);
    expect(api().enqueueFollowup("sha256:edit", "thr-edit", "bad\0goal")).toBe(false);
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual(before);

    // The editor passes its original value as a compare-and-swap token against stale saves.
    fireEvent.click(screen.getByRole("button", { name: "Queued follow-ups (2)" }));
    fireEvent.click(screen.getAllByRole("button", { name: "Edit follow-up" })[0]!);
    fireEvent.change(screen.getByRole("textbox", { name: "Queued follow-up text" }), { target: { value: "Stale editor save" } });
    act(() => {
      expect(api().editFollowup("sha256:edit", "thr-edit", a!.id, "Newest edit", "Goal A")).toBe(true);
    });
    expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Queued follow-up text" }));
    fireEvent.click(screen.getByRole("button", { name: "Save edit" }));
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Newest edit", "Goal B"]);
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.id)).toEqual(before.map(item => item.id));
    expect(screen.getByRole("alert")).toBeTruthy();
    expect((screen.getByRole("textbox", { name: "Queued follow-up text" }) as HTMLTextAreaElement).value).toBe("Stale editor save");

    // Discard is local-only; reopening starts from the latest committed queue text.
    fireEvent.click(screen.getByRole("button", { name: "Discard editing" }));
    fireEvent.click(screen.getAllByRole("button", { name: "Edit follow-up" })[0]!);
    expect((screen.getByRole("textbox", { name: "Queued follow-up text" }) as HTMLTextAreaElement).value).toBe("Newest edit");
    fireEvent.change(screen.getByRole("textbox", { name: "Queued follow-up text" }), { target: { value: "Discard this draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Discard editing" }));
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual(before.map(item => item.id === a!.id ? { ...item, goal: "Newest edit" } : item));
  });

  it("does not resurrect a handed-off item or write from stale callbacks after unmount", () => {
    const transport = runningTransport();
    const { api, view } = renderQueue(transport);
    act(() => {
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal A");
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal B");
    });
    const [a, b] = api().followupsFor("sha256:edit", "thr-edit").items;
    const staleEdit = api().editFollowup;
    const staleCancel = api().cancelFollowup;
    const target = { folderId: null, folderToken: "sha256:edit", threadId: "thr-edit" };

    act(() => {
      expect(api().cancelFollowup("sha256:edit", "thr-edit", a!.id)).toBe(true);
    });
    let unregister: () => void = () => {};
    act(() => { unregister = api().registerComposerEndpoint(target); });
    act(() => { transport.complete("c-edit"); });
    let claim: FollowupHandoffClaim | null = null;
    act(() => { claim = api().claimNextFollowup("sha256:edit", "thr-edit"); });
    expect(claim).toMatchObject({ item: { id: b!.id, goal: "Goal B", createdAt: b!.createdAt }, target });
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.id)).toEqual([b!.id]);
    let receipt: FollowupHandoffReceipt | null = null;
    act(() => { receipt = api().completeFollowupHandoff(claim!.claimId, target); });
    expect(receipt).toMatchObject({ claimId: claim!.claimId, item: claim!.item, target });
    expect(api().followupHandoff).toBeNull();
    expect(staleEdit("sha256:edit", "thr-edit", b!.id, "Resurrected", "Goal B")).toBe(false);
    expect(staleCancel("sha256:edit", "thr-edit", b!.id)).toBe(false);
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual([]);
    unregister();

    act(() => { api().enqueueFollowup("sha256:edit", "thr-edit", "After unmount"); });
    const persistedBefore = window.localStorage.getItem("sqwidix:followup_queue_v1");
    const [pending] = api().followupsFor("sha256:edit", "thr-edit").items;
    const disposedEdit = api().editFollowup;
    const disposedCancel = api().cancelFollowup;
    const disposedEnqueue = api().enqueueFollowup;
    const disposedClaim = api().claimNextFollowup;
    const disposedComplete = api().completeFollowupHandoff;
    const disposedRelease = api().releaseFollowupHandoff;
    const disposedRegister = api().registerComposerEndpoint;
    const disposedUnfreeze = api().unfreezeFollowups;
    view.unmount();
    expect(disposedEdit("sha256:edit", "thr-edit", pending!.id, "Late write", "After unmount")).toBe(false);
    expect(disposedCancel("sha256:edit", "thr-edit", pending!.id)).toBe(false);
    expect(disposedEnqueue("sha256:edit", "thr-edit", "Late enqueue")).toBe(false);
    expect(disposedClaim("sha256:edit", "thr-edit")).toBeNull();
    expect(disposedComplete("late", target)).toBeNull();
    expect(disposedRelease("late", target)).toBe(false);
    const lateCleanup = disposedRegister(target);
    lateCleanup();
    const nextOwner = renderQueue(new FakeCycleTransport());
    expect(disposedEdit("sha256:edit", "thr-edit", pending!.id, "Late write", "After unmount")).toBe(false);
    expect(disposedCancel("sha256:edit", "thr-edit", pending!.id)).toBe(false);
    expect(disposedEnqueue("sha256:edit", "thr-edit", "Late enqueue")).toBe(false);
    expect(disposedClaim("sha256:edit", "thr-edit")).toBeNull();
    expect(disposedComplete("late", target)).toBeNull();
    expect(disposedRelease("late", target)).toBe(false);
    disposedUnfreeze("sha256:edit", "thr-edit");
    expect(window.localStorage.getItem("sqwidix:followup_queue_v1")).toBe(persistedBefore);
    expect(nextOwner.api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["After unmount"]);
  });

  it("keeps a frozen queue frozen and unclaimable while its still-pending rows are managed", async () => {
    const transport = runningTransport();
    const { api } = renderQueue(transport);
    act(() => {
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal A");
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal B");
    });
    const target = { folderId: null, folderToken: "sha256:edit", threadId: "thr-edit" };
    let unregister: () => void = () => {};
    act(() => { unregister = api().registerComposerEndpoint(target); });
    const [a, b] = api().followupsFor("sha256:edit", "thr-edit").items;
    act(() => { transport.stop("c-edit", "graceful"); });
    await waitFor(() => expect(api().followupsFor("sha256:edit", "thr-edit").frozen).toBe(true));

    act(() => {
      expect(api().editFollowup("sha256:edit", "thr-edit", a!.id, "Edited while pending", "Goal A")).toBe(true);
      expect(api().cancelFollowup("sha256:edit", "thr-edit", b!.id)).toBe(true);
    });
    const frozen = api().followupsFor("sha256:edit", "thr-edit");
    expect(frozen.frozen).toBe(true);
    expect(frozen.items.map(item => [item.id, item.goal])).toEqual([[a!.id, "Edited while pending"]]);
    let claim: FollowupHandoffClaim | null = null;
    act(() => { claim = api().claimNextFollowup("sha256:edit", "thr-edit"); });
    expect(claim).toBeNull();
    expect(api().followupHandoff).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.id)).toEqual([a!.id]);

    act(() => { api().unfreezeFollowups("sha256:edit", "thr-edit"); });
    expect(api().followupsFor("sha256:edit", "thr-edit").frozen).toBe(false);
    act(() => { claim = api().claimNextFollowup("sha256:edit", "thr-edit"); });
    expect(claim).toMatchObject({ item: { id: a!.id, goal: "Edited while pending" }, target });
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.id)).toEqual([a!.id]);
    let receipt: FollowupHandoffReceipt | null = null;
    act(() => { receipt = api().completeFollowupHandoff(claim!.claimId, target); });
    expect(receipt?.item.goal).toBe("Edited while pending");
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual([]);
    unregister();
  });

  it("requires an active endpoint and valid exact target, issues one single-use receipt and never resurrects edited or cancelled rows", () => {
    const transport = runningTransport();
    const { api } = renderQueue(transport);
    act(() => {
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal A");
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal B");
      api().enqueueFollowup("sha256:other", "thr-edit", "Other goal");
    });
    const target = { folderId: null, folderToken: "sha256:edit", threadId: "thr-edit" };
    const otherTarget = { folderId: null, folderToken: "sha256:other", threadId: "thr-edit" };

    // No mounted endpoint (and no invalid target) yields no claim and leaves every queue row untouched.
    expect(api().claimNextFollowup("sha256:edit", "thr-edit")).toBeNull();
    let invalidCleanup: () => void = () => {};
    act(() => { invalidCleanup = api().registerComposerEndpoint({ folderId: null, folderToken: "", threadId: "thr-edit" }); });
    invalidCleanup();
    expect(api().claimNextFollowup("", "thr-edit")).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal A", "Goal B"]);

    // Cleanup for an old target must not dispose a newly registered target endpoint.
    let unregisterOld: () => void = () => {};
    let unregisterOther: () => void = () => {};
    act(() => {
      unregisterOld = api().registerComposerEndpoint(target);
      unregisterOther = api().registerComposerEndpoint(otherTarget);
      unregisterOld();
    });
    // An active non-terminal run blocks claiming without removing any row.
    expect(api().claimNextFollowup("sha256:edit", "thr-edit")).toBeNull();
    expect(api().followupHandoff).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal A", "Goal B"]);
    act(() => { transport.complete("c-edit"); });
    let otherClaim: FollowupHandoffClaim | null = null;
    act(() => { otherClaim = api().claimNextFollowup("sha256:other", "thr-edit"); });
    expect(otherClaim).toMatchObject({ item: { goal: "Other goal" }, target: otherTarget });
    let otherReceipt: FollowupHandoffReceipt | null = null;
    act(() => { otherReceipt = api().completeFollowupHandoff(otherClaim!.claimId, otherTarget); });
    expect(otherReceipt?.item.goal).toBe("Other goal");
    expect(api().followupsFor("sha256:other", "thr-edit").items).toEqual([]);
    unregisterOther();

    // One pending claim per provider; repeated claim does not pop the second row.
    // An old cleanup for the same target must not dispose the newer mounted endpoint.
    let unregisterFirst: () => void = () => {};
    let unregister: () => void = () => {};
    act(() => {
      unregisterFirst = api().registerComposerEndpoint(target);
      unregister = api().registerComposerEndpoint(target);
    });
    unregisterFirst();
    let first: FollowupHandoffClaim | null = null;
    let second: FollowupHandoffClaim | null = null;
    act(() => {
      first = api().claimNextFollowup("sha256:edit", "thr-edit");
      second = api().claimNextFollowup("sha256:edit", "thr-edit");
    });
    expect(first).toMatchObject({ item: { goal: "Goal A" }, target });
    expect(second).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal A", "Goal B"]);

    // Wrong target yields no receipt and does not disturb the exact row or pending claim.
    let wrongReceipt: FollowupHandoffReceipt | null = null;
    act(() => {
      wrongReceipt = api().completeFollowupHandoff(first!.claimId, { folderId: null, folderToken: "sha256:wrong", threadId: "thr-edit" });
    });
    expect(wrongReceipt).toBeNull();
    expect(api().followupHandoff?.claimId).toBe(first!.claimId);
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal A", "Goal B"]);

    // Exact receipt removes exactly one row and completes once; a duplicate call returns no receipt.
    let receipt: FollowupHandoffReceipt | null = null;
    let duplicate: FollowupHandoffReceipt | null = null;
    act(() => {
      receipt = api().completeFollowupHandoff(first!.claimId, target);
      duplicate = api().completeFollowupHandoff(first!.claimId, target);
    });
    expect(receipt).toMatchObject({ claimId: first!.claimId, item: first!.item, target });
    expect(duplicate).toBeNull();
    expect(api().followupHandoff).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal B"]);

    // Edit after claim denies the receipt and keeps the edited row; cancel keeps it removed.
    let claim: FollowupHandoffClaim | null = null;
    act(() => { claim = api().claimNextFollowup("sha256:edit", "thr-edit"); });
    expect(claim?.item.goal).toBe("Goal B");
    act(() => { expect(api().editFollowup("sha256:edit", "thr-edit", claim!.item.id, "Goal B edited", "Goal B")).toBe(true); });
    let staleReceipt: FollowupHandoffReceipt | null = null;
    act(() => { staleReceipt = api().completeFollowupHandoff(claim!.claimId, target); });
    expect(staleReceipt).toBeNull();
    expect(api().followupHandoff).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal B edited"]);

    let cancelClaim: FollowupHandoffClaim | null = null;
    act(() => { cancelClaim = api().claimNextFollowup("sha256:edit", "thr-edit"); });
    act(() => { expect(api().cancelFollowup("sha256:edit", "thr-edit", cancelClaim!.item.id)).toBe(true); });
    let cancelledReceipt: FollowupHandoffReceipt | null = null;
    act(() => { cancelledReceipt = api().completeFollowupHandoff(cancelClaim!.claimId, target); });
    expect(cancelledReceipt).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual([]);

    // Endpoint cleanup releases the pending claim only; the queue row stays intact.
    act(() => { api().enqueueFollowup("sha256:edit", "thr-edit", "Goal C"); });
    let cleanupClaim: FollowupHandoffClaim | null = null;
    act(() => { cleanupClaim = api().claimNextFollowup("sha256:edit", "thr-edit"); });
    expect(cleanupClaim?.item.goal).toBe("Goal C");
    act(() => { unregister(); });
    unregister(); // idempotent cleanup
    expect(api().followupHandoff).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal C"]);
    let releasedReceipt: FollowupHandoffReceipt | null = null;
    act(() => { releasedReceipt = api().completeFollowupHandoff(cleanupClaim!.claimId, target); });
    expect(releasedReceipt).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["Goal C"]);
  });

  it("refuses a persisted over-limit queue goal before receipt without truncating or removing the row", () => {
    const overGoal = "🦑".repeat(5_001);
    const key = "sha256:edit:thr-edit";
    window.localStorage.setItem("sqwidix:followup_queue_v1", JSON.stringify({
      items: { [key]: [{ id: "q-over", goal: overGoal, createdAt: 7 }] },
      frozen: {},
    }));
    const transport = runningTransport();
    transport.complete("c-edit");
    const { api } = renderQueue(transport);
    const target = { folderId: null, folderToken: "sha256:edit", threadId: "thr-edit" };
    let unregister: () => void = () => {};
    act(() => { unregister = api().registerComposerEndpoint(target); });
    let claim: FollowupHandoffClaim | null = null;
    act(() => { claim = api().claimNextFollowup("sha256:edit", "thr-edit"); });
    expect(claim?.item.goal).toBe(overGoal);
    const persisted = window.localStorage.getItem("sqwidix:followup_queue_v1");
    let receipt: FollowupHandoffReceipt | null = null;
    act(() => { receipt = api().completeFollowupHandoff(claim!.claimId, target); });
    expect(receipt).toBeNull();
    expect(api().followupHandoff).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items[0]?.goal).toBe(overGoal);
    expect(window.localStorage.getItem("sqwidix:followup_queue_v1")).toBe(persisted);
    unregister();
  });

  it("exposes the same queue actions with localized accessible names at a narrow viewport", () => {
    const transport = runningTransport();
    window.innerWidth = 320;
    const { api } = renderQueue(transport, "ru");
    act(() => { api().enqueueFollowup("sha256:edit", "thr-edit", "Задача А"); });
    fireEvent.click(screen.getByRole("button", { name: "В очереди (1)" }));
    fireEvent.click(screen.getByRole("button", { name: "Изменить задачу" }));
    const editor = screen.getByRole("textbox", { name: "Текст задачи в очереди" });
    expect(within(editor.closest("li")!).getByRole("button", { name: "Сохранить" })).toBeTruthy();
    expect(within(editor.closest("li")!).getByRole("button", { name: "Отменить редактирование" })).toBeTruthy();
    fireEvent.change(editor, { target: { value: "Изменённая задача" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    expect(api().followupsFor("sha256:edit", "thr-edit").items[0]!.goal).toBe("Изменённая задача");
    fireEvent.click(screen.getByRole("button", { name: "Убрать из очереди" }));
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual([]);
  });
});
