// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider, useCycle, type CycleContextValue } from "../../src/renderer/cycle/store";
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
    expect(api().composerRequest).toBeNull();
    expect(transport.listAll()[0]).toEqual(runningBefore);

    fireEvent.click(screen.getAllByRole("button", { name: "Cancel follow-up" })[1]!);
    queued = api().followupsFor("sha256:edit", "thr-edit");
    expect(queued.items.map(item => item.id)).toEqual([a!.id]);
    expect(queued.items[0]!.goal).toBe("Goal A — edited ✓ / изменено");
    expect(api().composerRequest).toBeNull();
    expect(start).not.toHaveBeenCalled();
    expect(steer).not.toHaveBeenCalled();
    expect(updateLimits).not.toHaveBeenCalled();
    expect(transport.listAll()[0]).toEqual(runningBefore);

    // Only the explicit Next action hands the edited text to the composer; it never auto-submits.
    act(() => { transport.complete("c-edit"); });
    await waitFor(() => expect(screen.getByRole("button", { name: "Next in composer" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Next in composer" }));
    expect(api().composerRequest).toBe("Goal A — edited ✓ / изменено");
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual([]);
    expect(start).not.toHaveBeenCalled();
    expect(steer).not.toHaveBeenCalled();
    expect(updateLimits).not.toHaveBeenCalled();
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

  it("does not resurrect a popped item or write from stale callbacks after unmount", () => {
    const transport = runningTransport();
    const { api, view } = renderQueue(transport);
    act(() => {
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal A");
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal B");
    });
    const [a, b] = api().followupsFor("sha256:edit", "thr-edit").items;
    const staleEdit = api().editFollowup;
    const staleCancel = api().cancelFollowup;

    act(() => {
      expect(api().cancelFollowup("sha256:edit", "thr-edit", a!.id)).toBe(true);
    });
    act(() => { transport.complete("c-edit"); });
    let popped: string | null = null;
    act(() => { popped = api().popNextFollowup("sha256:edit", "thr-edit"); });
    expect(popped).toBe("Goal B");
    expect(staleEdit("sha256:edit", "thr-edit", b!.id, "Resurrected", "Goal B")).toBe(false);
    expect(staleCancel("sha256:edit", "thr-edit", b!.id)).toBe(false);
    expect(api().composerRequest).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual([]);

    act(() => { api().enqueueFollowup("sha256:edit", "thr-edit", "After unmount"); });
    const persistedBefore = window.localStorage.getItem("sqwidix:followup_queue_v1");
    const [pending] = api().followupsFor("sha256:edit", "thr-edit").items;
    const disposedEdit = api().editFollowup;
    const disposedCancel = api().cancelFollowup;
    const disposedEnqueue = api().enqueueFollowup;
    const disposedPop = api().popNextFollowup;
    const disposedUnfreeze = api().unfreezeFollowups;
    view.unmount();
    expect(disposedEdit("sha256:edit", "thr-edit", pending!.id, "Late write", "After unmount")).toBe(false);
    expect(disposedCancel("sha256:edit", "thr-edit", pending!.id)).toBe(false);
    expect(disposedEnqueue("sha256:edit", "thr-edit", "Late enqueue")).toBe(false);
    const nextOwner = renderQueue(new FakeCycleTransport());
    expect(disposedEdit("sha256:edit", "thr-edit", pending!.id, "Late write", "After unmount")).toBe(false);
    expect(disposedCancel("sha256:edit", "thr-edit", pending!.id)).toBe(false);
    expect(disposedPop("sha256:edit", "thr-edit")).toBeNull();
    disposedUnfreeze("sha256:edit", "thr-edit");
    expect(window.localStorage.getItem("sqwidix:followup_queue_v1")).toBe(persistedBefore);
    expect(nextOwner.api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.goal)).toEqual(["After unmount"]);
  });

  it("keeps a frozen queue frozen and unpoppable while its still-pending rows are managed", async () => {
    const transport = runningTransport();
    const { api } = renderQueue(transport);
    act(() => {
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal A");
      api().enqueueFollowup("sha256:edit", "thr-edit", "Goal B");
    });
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
    let popped: string | null = "unexpected";
    act(() => { popped = api().popNextFollowup("sha256:edit", "thr-edit"); });
    expect(popped).toBeNull();
    expect(api().followupsFor("sha256:edit", "thr-edit").items.map(item => item.id)).toEqual([a!.id]);

    act(() => { api().unfreezeFollowups("sha256:edit", "thr-edit"); });
    expect(api().followupsFor("sha256:edit", "thr-edit").frozen).toBe(false);
    act(() => { popped = api().popNextFollowup("sha256:edit", "thr-edit"); });
    expect(popped).toBe("Edited while pending");
    expect(api().followupsFor("sha256:edit", "thr-edit").items).toEqual([]);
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
