// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { StudioProvider, useStudio } from "../../src/renderer/studio";

const key = "sqwidix:conversations_v1";
type WriteSpy = { mock: { calls: [name: string, value: string][] } };
const conversationWrites = (write: WriteSpy) => write.mock.calls.filter(([name]) => name === key);

function mountStudio() {
  return renderHook(useStudio, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <LanguageProvider>
        <StudioProvider>{children}</StudioProvider>
      </LanguageProvider>
    ),
  });
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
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
  it("BASELINE: coalesces distinct real edits at a fixed deadline and writes only the newest snapshot", () => {
    vi.useFakeTimers();
    const view = mountStudio();
    const write = vi.spyOn(Storage.prototype, "setItem");

    act(() => view.result.current.setDraft("First fake draft"));
    act(() => vi.advanceTimersByTime(400));
    act(() => view.result.current.setDraft("Newest fake draft"));
    const immediate = conversationWrites(write).length;
    act(() => vi.advanceTimersByTime(100));
    const written = conversationWrites(write);

    expect({ immediate, timed: written.length }).toEqual({ immediate: 0, timed: 1 });
    expect(written[0]?.[1]).toContain("Newest fake draft");
    expect(written[0]?.[1]).not.toContain("First fake draft");
    expect(written[0]?.[0]).toBe(key);
    act(() => vi.advanceTimersByTime(500));
    expect(conversationWrites(write)).toHaveLength(1);
    expect(written[0]?.[1]).toContain("Newest fake draft");
  });

  it("BASELINE: shows a sanitized local quota warning without exposing the draft or storage exception", () => {
    vi.useFakeTimers();
    const view = mountStudio();
    act(() => view.result.current.announce("Separate ordinary notice"));
    const originalWrite = Storage.prototype.setItem.bind(window.localStorage);
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation((name, value) => {
      if (name === key) throw new DOMException("Raw fake quota detail", "QuotaExceededError");
      originalWrite(name, value);
    });
    const preserved = window.localStorage.getItem(key);

    act(() => view.result.current.setDraft("Private fake draft body"));
    act(() => vi.advanceTimersByTime(500));
    expect(conversationWrites(write)).toHaveLength(1);
    expect(view.result.current.notice).toContain("Separate ordinary notice");
    expect(view.result.current.notice).toMatch(/not saved|не сохран/i);
    expect(view.result.current.notice).not.toContain("Raw fake quota detail");
    expect(view.result.current.notice).not.toContain("Private fake draft body");
    expect(preserved?.includes("Private fake draft body")).not.toBe(true);
    expect(window.localStorage.getItem(key)).toBe(preserved);
    expect(view.result.current.draft).toBe("Private fake draft body");
  });

  it("BASELINE: preserves malformed stored bytes and performs no mount write", () => {
    vi.useFakeTimers();
    const malformed = '{"stored":[],"pinned":[],"drafts":{"empty:local":"DO_NOT_LOG_RAW"},';
    window.localStorage.setItem(key, malformed);
    const write = vi.spyOn(Storage.prototype, "setItem");

    mountStudio();
    expect({ raw: window.localStorage.getItem(key), writes: conversationWrites(write).length }).toEqual({
      raw: malformed,
      writes: 0,
    });
    act(() => vi.advanceTimersByTime(500));
    expect({ raw: window.localStorage.getItem(key), writes: conversationWrites(write).length }).toEqual({
      raw: malformed,
      writes: 0,
    });
  });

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
