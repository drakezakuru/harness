// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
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

describe("Followup queue", () => {
  it("caps at 10 per (folderToken, threadId), freezes on stop/budget_exceeded, and persists across reload", async () => {
    const transport = new FakeCycleTransport();
    transport.startCycle({
      cycleId: "c-fu",
      folderId: "f-fu",
      folderToken: "sha256:fu123",
      folderName: "fu-repo",
      draft: {
        goal: "Primary run",
        preset: "custom",
        role: "lead",
        permission: "ask",
        planBeforeEdit: false,
        deadlineKind: "until_stop",
        deadlineMinutes: 60,
        network: "denied",
        usageTracked: false,
        overrideBadge: false,
      },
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
});
