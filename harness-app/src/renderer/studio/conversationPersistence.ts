export const CONVERSATION_SAVE_DELAY_MS = 500;

export type PersistenceIssue = "invalid-schema-v1" | "storage-read-failed" | "write-failed";
export type WriteOutcome = "written" | "unchanged" | "write-failed" | "disposed";
export type RestoreResult<T> = {
  status: "empty" | "valid" | "invalid" | "read-failed";
  code: PersistenceIssue | null;
  value: T | null;
  serialized: string | null;
};

/** Restore only the named record; malformed bytes and caught errors never enter results. */
export function restoreConversation<T>(key: string, validate: (value: unknown) => T | null): RestoreResult<T> {
  let raw: string | null;
  try {
    raw = window.localStorage.getItem(key);
  } catch {
    return { status: "read-failed", code: "storage-read-failed", value: null, serialized: null };
  }
  if (raw === null) return { status: "empty", code: null, value: null, serialized: null };
  try {
    const value = validate(JSON.parse(raw));
    if (value === null) return { status: "invalid", code: "invalid-schema-v1", value: null, serialized: null };
    return { status: "valid", code: null, value, serialized: raw };
  } catch {
    return { status: "invalid", code: "invalid-schema-v1", value: null, serialized: null };
  }
}

type WriterOptions = {
  key: string;
  restoredValue: string | null;
  onIssueChange: (issue: PersistenceIssue | null) => void;
};

/** One local writer: fixed deadline, immutable pending strings, and success-only dedupe. */
export function createConversationPersistence({ key, restoredValue, onIssueChange }: WriterOptions) {
  let lastSuccessful = restoredValue;
  let pending: string | null = null;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let failed = false;
  let disposed = false;

  function write(notify: boolean): WriteOutcome {
    if (disposed) return "disposed";
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
    if (pending === null) return "unchanged";
    const serialized = pending;
    if (!failed && serialized === lastSuccessful) {
      pending = null;
      return "unchanged";
    }
    try {
      window.localStorage.setItem(key, serialized);
      lastSuccessful = serialized;
      pending = null;
      failed = false;
      if (notify) onIssueChange(null); // resolution follows an actual successful write only
      return "written";
    } catch {
      pending = serialized; // an attempted value is never treated as durable
      if (!failed) {
        failed = true;
        if (notify) onIssueChange("write-failed");
      }
      return "write-failed";
    }
  }

  function flush(): WriteOutcome {
    return write(true);
  }

  const lifecycleFlush = () => { flush(); };
  const hiddenFlush = () => {
    if (document.visibilityState === "hidden" || document.hidden) flush();
  };
  window.addEventListener("blur", lifecycleFlush);
  window.addEventListener("pagehide", lifecycleFlush);
  window.addEventListener("beforeunload", lifecycleFlush);
  document.addEventListener("visibilitychange", hiddenFlush);

  return {
    schedule(serialized: string): void {
      if (disposed) return;
      if (!failed && pending === null && serialized === lastSuccessful) return;
      pending = serialized;
      if (timer === undefined) {
        timer = setTimeout(() => {
          timer = undefined;
          flush();
        }, CONVERSATION_SAVE_DELAY_MS);
      }
    },
    flush,
    dispose(): void {
      if (disposed) return;
      window.removeEventListener("blur", lifecycleFlush);
      window.removeEventListener("pagehide", lifecycleFlush);
      window.removeEventListener("beforeunload", lifecycleFlush);
      document.removeEventListener("visibilitychange", hiddenFlush);
      write(false); // one final attempt, but never notify an unmounted view
      disposed = true;
    },
  };
}
