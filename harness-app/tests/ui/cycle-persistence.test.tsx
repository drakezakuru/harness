// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { StudioProvider, useStudio } from "../../src/renderer/studio";

afterEach(() => {
  cleanup();
  window.localStorage.clear();
});

function PersistenceHarness() {
  const { threads, pinned, draft, submit, pinThread, setDraft, selectThread } = useStudio();
  return (
    <div>
      <button type="button" onClick={() => submit("Initial persisted note")}>
        Save thread
      </button>
      <button type="button" onClick={() => threads[0] && pinThread(threads[0].id)}>
        Pin first
      </button>
      <button type="button" onClick={() => setDraft("Unsent draft text")}>
        Save draft
      </button>
      <button type="button" onClick={() => threads[0] && selectThread(threads[0].id)}>
        Restore thread
      </button>
      <div data-testid="state">{`${threads.length}:${pinned.length}:${draft}:${threads[0]?.title ?? ""}`}</div>
    </div>
  );
}

describe("Durable conversation persistence", () => {
  it("persists threads, pins, and unsent drafts across remount/reload", () => {
    const first = render(
      <LanguageProvider>
        <StudioProvider>
          <PersistenceHarness />
        </StudioProvider>
      </LanguageProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Save thread" }));
    fireEvent.click(screen.getByRole("button", { name: "Pin first" }));
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    expect(screen.getByTestId("state").textContent).toBe("1:1:Unsent draft text:Initial persisted note");

    first.unmount();

    render(
      <LanguageProvider>
        <StudioProvider>
          <PersistenceHarness />
        </StudioProvider>
      </LanguageProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Restore thread" }));
    expect(screen.getByTestId("state").textContent).toBe("1:1:Unsent draft text:Initial persisted note");
  });
});
