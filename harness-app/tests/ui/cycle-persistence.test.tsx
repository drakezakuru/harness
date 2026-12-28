// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { StudioProvider, useStudio } from "../../src/renderer/studio";
import { useConversations } from "../../src/renderer/studio/conversations";
import { CONVERSATION_SAVE_DELAY_MS, createConversationPersistence } from "../../src/renderer/studio/conversationPersistence";
import { useBeforeLeave } from "../../src/renderer/studio/useBeforeLeave";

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

function mountConversations() {
  return renderHook(() => {
    const chat = useConversations(null, () => {}, () => {});
    useBeforeLeave(chat.hasComposerDrafts);
    return chat;
  }, { wrapper: LanguageProvider });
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

const validThread = {
  id: "saved-thread",
  title: { en: "Saved review", ru: "Сохранённое ревью" },
  folderId: null,
  updated: 1700000000000,
  running: true,
  messages: [
    { id: "user-message", role: "user", text: "Saved user text" },
    {
      id: "card-message",
      role: "card",
      text: { en: "Card text", ru: "Текст карточки" },
      agent: "Review",
      seconds: 2,
      card: {
        title: { en: "Review summary", ru: "Итог ревью" },
        html: "<p>Fabricated safe fixture</p>",
        actions: [{ label: "Open", payload: "Local action", requiresHumanGesture: true }],
        interactive: true,
        requireHumanGesture: false,
      },
      suggestions: [{ label: "Suggestion", description: "Fixture only", prompt: "Do not submit", blocking: false }],
    },
  ],
  agents: [{ name: "Studio", status: "running" }],
  completed: 0,
  total: 1,
};
const validRecord = {
  stored: [validThread],
  pinned: [validThread.id],
  drafts: { [validThread.id]: "Сохранённый fake draft" },
  model: "Local notes",
};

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

    const view = mountStudio();
    expect({ raw: window.localStorage.getItem(key), writes: conversationWrites(write).length }).toEqual({
      raw: malformed,
      writes: 0,
    });
    act(() => vi.advanceTimersByTime(500));
    expect({ raw: window.localStorage.getItem(key), writes: conversationWrites(write).length }).toEqual({
      raw: malformed,
      writes: 0,
    });
    expect(view.result.current.persistenceRestore).toEqual({ status: "invalid", code: "invalid-schema-v1" });
    expect(view.result.current.notice).toMatch(/not restored|не восстановлен/i);
    expect(view.result.current.notice).not.toContain("DO_NOT_LOG_RAW");

    act(() => view.result.current.setDraft("Permitted explicit fake edit"));
    expect(window.localStorage.getItem(key)).toBe(malformed);
    act(() => vi.advanceTimersByTime(500));
    expect(conversationWrites(write)).toHaveLength(1);
    expect(JSON.parse(window.localStorage.getItem(key)!)).toMatchObject({
      stored: [],
      pinned: [],
      drafts: { "empty:local": "Permitted explicit fake edit" },
      model: "Local review",
    });
    expect(view.result.current.notice).toBeNull();
  });

  it("retries only the newest pending value, preserves ordinary notices, and recovers after real writes", () => {
    vi.useFakeTimers();
    const view = mountStudio();
    act(() => view.result.current.announce("Separate ordinary notice"));
    const originalWrite = Storage.prototype.setItem.bind(window.localStorage);
    let blocked = true;
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation((name, value) => {
      if (blocked && name === key) throw new DOMException("Raw fake quota detail", "QuotaExceededError");
      originalWrite(name, value);
    });

    act(() => view.result.current.setDraft("First fake pending"));
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));
    expect(conversationWrites(write)).toHaveLength(1);
    const warning = view.result.current.notice;
    expect(warning).toContain("Separate ordinary notice");
    expect(warning).toContain("Local draft not saved");

    act(() => view.result.current.setDraft("Newest fake pending"));
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));
    expect(conversationWrites(write)).toHaveLength(2);
    expect(view.result.current.notice).toBe(warning); // one warning for the unresolved sequence
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS * 4));
    expect(conversationWrites(write)).toHaveLength(2); // no background retries

    blocked = false;
    act(() => window.dispatchEvent(new Event("blur")));
    expect(conversationWrites(write)).toHaveLength(3);
    const saved = window.localStorage.getItem(key)!;
    expect(saved).toContain("Newest fake pending");
    expect(saved).not.toContain("First fake pending");
    expect(view.result.current.notice).toBe("Separate ordinary notice");
    act(() => window.dispatchEvent(new Event("blur")));
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));
    expect(conversationWrites(write)).toHaveLength(3); // last successful string deduplicates

    blocked = true;
    act(() => view.result.current.setDraft("Later distinct failure"));
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));
    expect(conversationWrites(write)).toHaveLength(4);
    expect(view.result.current.notice).toContain("Separate ordinary notice");
    expect(view.result.current.notice).toContain("Local draft not saved"); // real recovery permits a new warning
  });

  it("uses Russian save copy and keeps clearNotice as dismissal, not durable recovery", () => {
    vi.useFakeTimers();
    window.localStorage.setItem("harness.studio.language.v1", "ru");
    const view = mountStudio();
    const originalWrite = Storage.prototype.setItem.bind(window.localStorage);
    let blocked = true;
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation((name, value) => {
      if (blocked && name === key) throw new DOMException("Raw fake quota detail", "QuotaExceededError");
      originalWrite(name, value);
    });

    act(() => view.result.current.setDraft("Первый fake черновик"));
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));
    expect(view.result.current.notice).toContain("Черновик не сохранён");
    expect(view.result.current.notice).not.toContain("Local draft not saved");
    act(() => view.result.current.clearNotice());
    expect(view.result.current.notice).toBeNull();

    act(() => view.result.current.setDraft("Повторный fake черновик"));
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));
    expect(view.result.current.notice).toBeNull(); // dismissed unresolved failure stays silent
    blocked = false;
    act(() => view.result.current.setDraft("Восстановленный fake черновик"));
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));
    expect(view.result.current.notice).toBeNull();

    act(() => view.result.current.announce("Обычное уведомление"));
    blocked = true;
    act(() => view.result.current.setDraft("Новая fake ошибка"));
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));
    expect(conversationWrites(write)).toHaveLength(4);
    expect(view.result.current.notice).toContain("Обычное уведомление");
    expect(view.result.current.notice).toContain("Черновик не сохранён");
  });

  it("rejects unexpected schema-v1 shapes without restoring or overwriting unknown bytes", () => {
    vi.useFakeTimers();
    const invalidRecords = [
      JSON.stringify({ ...validRecord, model: "Unsupported model" }),
      JSON.stringify({ ...validRecord, drafts: { bad: 17 } }),
      JSON.stringify({ ...validRecord, unknown: { arbitrary: "shape" } }),
      JSON.stringify({ ...validRecord, stored: [{ ...validThread, messages: [{ ...validThread.messages[0]!, text: { en: "Missing locale" } }] }] }),
    ];
    const seed = Storage.prototype.setItem.bind(window.localStorage);
    const write = vi.spyOn(Storage.prototype, "setItem");

    for (const malformed of invalidRecords) {
      seed(key, malformed);
      const view = mountConversations();
      expect(view.result.current.persistenceRestore).toEqual({ status: "invalid", code: "invalid-schema-v1" });
      act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS * 2));
      expect(window.localStorage.getItem(key)).toBe(malformed);
      view.unmount();
      expect(window.localStorage.getItem(key)).toBe(malformed);
      expect(conversationWrites(write)).toHaveLength(0);
    }
  });

  it("restores valid V1 records byte-for-byte without duplicate writes and preserves leave warnings", () => {
    vi.useFakeTimers();
    const raw = JSON.stringify(validRecord, null, 2);
    window.localStorage.setItem(key, raw);
    const write = vi.spyOn(Storage.prototype, "setItem");
    const first = mountConversations();

    expect(first.result.current.persistenceRestore).toEqual({ status: "valid", code: null });
    expect(first.result.current.pinned).toEqual([validThread.id]);
    expect(first.result.current.model).toBe("Local notes");
    act(() => first.result.current.selectThread(validThread.id));
    expect(first.result.current.draft).toBe(validRecord.drafts[validThread.id]);
    expect(first.result.current.threads[0]).toMatchObject({ id: validThread.id, title: "Saved review", running: false });
    expect(first.result.current.threads[0]?.messages[1]?.card).toMatchObject({
      title: "Review summary",
      interactive: true,
      requireHumanGesture: false,
    });
    const leave = new Event("beforeunload", { cancelable: true });
    act(() => window.dispatchEvent(leave));
    expect(leave.defaultPrevented).toBe(true);
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS * 2));
    expect(conversationWrites(write)).toHaveLength(0);
    expect(window.localStorage.getItem(key)).toBe(raw);
    first.unmount();
    expect(window.localStorage.getItem(key)).toBe(raw);

    const second = mountConversations();
    act(() => second.result.current.selectThread(validThread.id));
    expect(second.result.current.pinned).toEqual([validThread.id]);
    expect(second.result.current.model).toBe("Local notes");
    expect(second.result.current.draft).toBe(validRecord.drafts[validThread.id]);
    expect(second.result.current.threads[0]?.messages).toHaveLength(2);
    expect(conversationWrites(write)).toHaveLength(0);
    second.unmount();
    expect(window.localStorage.getItem(key)).toBe(raw);
  });

  it("flushes lifecycle changes once and leaves no durable claim or later work after failed disposal", () => {
    vi.useFakeTimers();
    const view = mountStudio();
    const originalWrite = Storage.prototype.setItem.bind(window.localStorage);
    let blocked = false;
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation((name, value) => {
      if (blocked && name === key) throw new DOMException("Fake storage refused", "QuotaExceededError");
      originalWrite(name, value);
    });

    act(() => view.result.current.setDraft("Blur fake draft"));
    act(() => window.dispatchEvent(new Event("blur")));
    expect(conversationWrites(write)).toHaveLength(1);
    act(() => {
      window.dispatchEvent(new Event("blur"));
      window.dispatchEvent(new Event("pagehide"));
    });
    expect(conversationWrites(write)).toHaveLength(1);
    const leave = new Event("beforeunload", { cancelable: true });
    act(() => window.dispatchEvent(leave));
    expect(leave.defaultPrevented).toBe(true);
    expect(conversationWrites(write)).toHaveLength(1);

    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    act(() => view.result.current.setDraft("Hidden fake draft"));
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    expect(conversationWrites(write)).toHaveLength(2);
    const preserved = window.localStorage.getItem(key);
    expect(preserved).toContain("Hidden fake draft");

    blocked = true;
    act(() => view.result.current.setDraft("Unsaved lifecycle fake draft"));
    act(() => window.dispatchEvent(new Event("pagehide")));
    expect(conversationWrites(write)).toHaveLength(3);
    const warning = view.result.current.notice;
    expect(warning).toContain("Local draft not saved");
    expect(window.localStorage.getItem(key)).toBe(preserved);
    view.unmount();
    expect(conversationWrites(write)).toHaveLength(4); // silent final attempt, not a durable success
    expect(window.localStorage.getItem(key)).toBe(preserved);
    expect(view.result.current.notice).toBe(warning);

    blocked = false;
    act(() => {
      vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS * 5);
      window.dispatchEvent(new Event("blur"));
      window.dispatchEvent(new Event("pagehide"));
      window.dispatchEvent(new Event("beforeunload"));
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(conversationWrites(write)).toHaveLength(4);
    expect(view.result.current.notice).toBe(warning); // no post-disposal recovery claim
  });

  it("captures pending snapshots by immutable value and stays silent after writer disposal", () => {
    vi.useFakeTimers();
    const originalWrite = Storage.prototype.setItem.bind(window.localStorage);
    let blocked = false;
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation((name, value) => {
      if (blocked && name === key) throw new DOMException("Fake direct quota detail", "QuotaExceededError");
      originalWrite(name, value);
    });
    const listener = vi.fn();
    const writer = createConversationPersistence({ key, restoredValue: null, onIssueChange: listener });
    const first = { text: "First serialized fixture" };
    const newest = { text: "Newest serialized fixture" };
    writer.schedule(JSON.stringify(first));
    writer.schedule(JSON.stringify(newest));
    first.text = "MUTATED_FIRST";
    newest.text = "MUTATED_NEWEST";
    act(() => vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS));

    expect(conversationWrites(write)).toHaveLength(1);
    expect(conversationWrites(write)[0]?.[1]).toContain("Newest serialized fixture");
    expect(conversationWrites(write)[0]?.[1]).not.toContain("MUTATED_");
    expect(writer.flush()).toBe("unchanged");
    expect(conversationWrites(write)).toHaveLength(1);

    blocked = true;
    writer.schedule(JSON.stringify({ text: "Pending retry fixture" }));
    expect(writer.flush()).toBe("write-failed");
    expect(writer.flush()).toBe("write-failed");
    const attempts = conversationWrites(write).length;
    listener.mockClear();
    writer.dispose();
    expect(conversationWrites(write)).toHaveLength(attempts + 1);
    expect(listener).not.toHaveBeenCalled();
    writer.schedule(JSON.stringify({ text: "Ignored after disposal" }));
    expect(writer.flush()).toBe("disposed");
    act(() => {
      vi.advanceTimersByTime(CONVERSATION_SAVE_DELAY_MS * 4);
      window.dispatchEvent(new Event("blur"));
      window.dispatchEvent(new Event("pagehide"));
      window.dispatchEvent(new Event("beforeunload"));
    });
    expect(conversationWrites(write)).toHaveLength(attempts + 1);
    expect(listener).not.toHaveBeenCalled();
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
