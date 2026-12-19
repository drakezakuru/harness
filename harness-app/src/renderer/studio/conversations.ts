import { useEffect, useMemo, useRef, useState } from "react";
import { newId } from "../api/client";
import { copy, textFor, useI18n, type Copy, type Language } from "../i18n";
import type { StudioMessage, StudioThread } from "./types";

const CONV_STORAGE_KEY = "sqwidix:conversations_v1";

type StoredMessage = Omit<StudioMessage, "text" | "card"> & {
  text: Copy;
  card?: {
    title: Copy;
    html: Copy;
    actions?: { label: Copy; payload: Copy; requiresHumanGesture?: boolean }[];
    interactive?: boolean;
    requireHumanGesture?: boolean;
  };
};
type StoredThread = Omit<StudioThread, "title" | "messages"> & { title: Copy; messages: StoredMessage[] };
type Place = { thread: string | null; folder: string | null };

interface PersistedConversations {
  stored: StoredThread[];
  pinned: string[];
  drafts: Record<string, string>;
  model: string;
}

const models = ["Local review", "Local notes"];

function loadPersisted(): PersistedConversations {
  try {
    const raw = window.localStorage.getItem(CONV_STORAGE_KEY);
    if (!raw) return { stored: [], pinned: [], drafts: {}, model: models[0]! };
    const parsed = JSON.parse(raw) as Partial<PersistedConversations>;
    const stored = Array.isArray(parsed.stored)
      ? parsed.stored.map((t) => ({ ...t, running: false })) // interrupted timer runs are not active after reload
      : [];
    const pinned = Array.isArray(parsed.pinned) ? parsed.pinned.filter((x): x is string => typeof x === "string") : [];
    const drafts =
      parsed.drafts && typeof parsed.drafts === "object" && !Array.isArray(parsed.drafts)
        ? (parsed.drafts as Record<string, string>)
        : {};
    const model = typeof parsed.model === "string" && models.includes(parsed.model) ? parsed.model : models[0]!;
    return { stored, pinned, drafts, model };
  } catch {
    return { stored: [], pinned: [], drafts: {}, model: models[0]! };
  }
}

function savePersisted(data: PersistedConversations): void {
  try {
    window.localStorage.setItem(CONV_STORAGE_KEY, JSON.stringify(data));
  } catch {
    // ignore storage failures in private browsing or tight quotas
  }
}

function message(role: StudioMessage["role"], text: Copy): StoredMessage {
  return { id: newId(), role, text };
}

const stopped = copy("Local example stopped.", "Локальный пример остановлен.");
const noteAdded = copy("Note added to this thread.", "Запись добавлена в локальный диалог.");
const followUp = copy("Follow-up added to this review.", "Уточнение добавлено к этому разбору.");
const noteReply = copy(
  "Your note is saved in this window. It was not sent to a model or agent.",
  "Заметка сохранена в этом окне. Она не отправлялась модели или агенту.",
);
const reviewReply = copy(
  "Comment saved in this thread. Open **Diff** and select a line to add a more precise note. No agent was started.",
  "Комментарий сохранён в этом диалоге. Можно открыть **Diff**, выбрать строку и добавить к ней уточнение. Агент не запускался.",
);

function displayThread(thread: StoredThread, lang: Language): StudioThread {
  const show = (value: Copy) => textFor(value, lang);
  return {
    ...thread,
    title: show(thread.title),
    messages: thread.messages.map(({ card, text, ...m }) => ({
      ...m,
      text: show(text),
      card: card && {
        title: show(card.title),
        html: show(card.html),
        actions: card.actions?.map((a) => ({
          label: show(a.label),
          payload: show(a.payload),
          requiresHumanGesture: a.requiresHumanGesture,
        })),
        interactive: card.interactive,
        requireHumanGesture: card.requireHumanGesture,
      },
    })),
  };
}

function updateStudioAgent(thread: StoredThread, status: "running" | "stopped" | "done"): StudioThread["agents"] {
  return [...thread.agents.filter((a) => a.name !== "Studio"), { name: "Studio", status }];
}

export function useConversations(
  folderId: string | null,
  switchFolder: (id: string | null) => void,
  dismiss: () => void,
) {
  const { language } = useI18n();
  const initial = useMemo(() => loadPersisted(), []);
  const [stored, setThreads] = useState<StoredThread[]>(() => initial.stored);
  const threads = useMemo(() => stored.map((t) => displayThread(t, language)), [stored, language]);
  const [pinned, setPinned] = useState<string[]>(() => initial.pinned);
  const [drafts, setDrafts] = useState<Record<string, string>>(() => initial.drafts);
  const [model, setModelName] = useState(() => initial.model);
  const [history, setHistory] = useState<{ places: Place[]; at: number }>({
    places: [{ thread: null, folder: folderId }],
    at: 0,
  });
  const timers = useRef(new Map<string, ReturnType<typeof setTimeout>>());

  useEffect(() => {
    const active = timers.current;
    return () => {
      active.forEach(clearTimeout);
      active.clear();
    };
  }, []);

  useEffect(() => {
    savePersisted({ stored, pinned, drafts, model });
  }, [stored, pinned, drafts, model]);

  const id = history.places[history.at]!.thread;
  const thread = threads.find((t) => t.id === id) ?? null;
  const draftKey = id ?? `empty:${folderId ?? "local"}`;
  const draft = drafts[draftKey] ?? "";
  const renderedFolder = useRef(folderId);
  renderedFolder.current = folderId;

  function setDraft(value: string) {
    setDrafts((all) => ({ ...all, [draftKey]: value }));
  }

  function navigate(next: string | null, project = folderId) {
    const from = renderedFolder.current;
    dismiss();
    setHistory((h) => {
      const place = { thread: next, folder: project };
      if (h.places[h.at]!.thread === next && from === project) return h;
      return { places: [...h.places.slice(0, h.at), { thread: h.places[h.at]!.thread, folder: from }, place], at: h.at + 1 };
    });
  }

  function selectThread(next: string) {
    const item = stored.find((v) => v.id === next);
    if (item) {
      switchFolder(item.folderId);
      navigate(next, item.folderId);
    }
  }

  /** W047-12: switch the window to a newly created session (e.g. from `presets.apply`). */
  function openSessionThread(sessionId: string, title: string, note: string) {
    const target = `session:${sessionId}`;
    const existing = stored.find((v) => v.id === target);
    if (existing) {
      switchFolder(existing.folderId);
      navigate(target, existing.folderId);
      return;
    }
    const now = Date.now();
    const created: StoredThread = {
      id: target,
      title: title.replace(/\s+/g, " ").trim().slice(0, 80) || sessionId,
      updated: now,
      folderId,
      running: false,
      messages: [message("tool", note)],
      agents: [],
      completed: 0,
      total: 0,
    };
    setThreads((all) => [created, ...all.filter((item) => item.id !== target)]);
    navigate(target, folderId);
  }

  function travel(offset: number) {
    const at = history.at + offset,
      place = history.places[at];
    if (!place) return;
    switchFolder(place.folder);
    dismiss();
    setHistory({ ...history, at });
  }

  function stopThread(stopId: string) {
    clearTimeout(timers.current.get(stopId));
    timers.current.delete(stopId);
    setThreads((all) =>
      all.map((t) =>
        t.id === stopId && t.running
          ? {
              ...t,
              running: false,
              updated: Date.now(),
              agents: updateStudioAgent(t, "stopped"),
              messages: [...t.messages, { ...message("tool", stopped), agent: "Studio" }],
            }
          : t,
      ),
    );
  }

  function submit(input: string, source: "composer" | "external" = "external") {
    const text = input.trim();
    if (!text || text.length > 20000) return;
    const target = thread?.id ?? newId(),
      now = Date.now(),
      note = message("user", text);
    if (source === "composer") setDraft("");
    else if (!thread && draft) {
      setDrafts((all) => ({ ...all, [draftKey]: "", [target]: all[draftKey] ?? "" }));
    }
    if (!thread) navigate(target);
    setThreads((all) => {
      const prev = all.find((t) => t.id === target);
      const t: StoredThread = prev ?? {
        id: target,
        title: text.replace(/\s+/g, " ").slice(0, 80),
        updated: now,
        folderId,
        running: false,
        messages: [],
        agents: [],
        completed: 0,
        total: 0,
      };
      const next: StoredThread = {
        ...t,
        updated: now,
        running: true,
        total: t.total + 1,
        agents: updateStudioAgent(t, "running"),
        messages: [...t.messages, note, { ...message("tool", prev?.running ? followUp : noteAdded), agent: "Studio" }],
      };
      return [next, ...all.filter((item) => item.id !== target)];
    });
    clearTimeout(timers.current.get(target));
    timers.current.set(
      target,
      setTimeout(() => {
        timers.current.delete(target);
        setThreads((all) =>
          all.map((t) => {
            if (t.id !== target || !t.running) return t;
            const reply = message("assistant", model === "Local notes" ? noteReply : reviewReply);
            return {
              ...t,
              running: false,
              completed: t.total,
              updated: Date.now(),
              agents: updateStudioAgent(t, "done"),
              messages: [...t.messages, { ...reply, agent: "Studio" }],
            };
          }),
        );
      }, 1300),
    );
    return target;
  }

  function exampleThread() {
    const t: StoredThread = {
      id: newId(),
      title: copy("Welcome screen review", "Ревью приветственного экрана"),
      folderId,
      updated: Date.now(),
      running: false,
      completed: 2,
      total: 2,
      agents: [
        { name: "Design", status: "done" },
        { name: "Review", status: "done" },
      ],
      messages: [
        message(
          "user",
          copy("Review the welcome message and the workspace layout.", "Проверь текст приветствия и оформление рабочего пространства."),
        ),
        {
          ...message(
            "thought",
            copy(
              "Example outline: review the copy first, then the interface states.",
              "Сводка примера: сначала текст, затем состояния интерфейса.",
            ),
          ),
          agent: "Design",
          seconds: 2,
        },
        {
          ...message("tool", copy("Reviewed lines in docs/welcome.md.", "Просмотрены строки docs/welcome.md.")),
          agent: "Design",
        },
        {
          ...message(
            "assistant",
            copy(
              "Suggested prompt: **Open a local diff and leave a comment on a line.** The inspector shows the changes for this example.",
              "Вариант приглашения: **Откройте локальный diff и оставьте комментарий к строке.** Изменения для этого примера показаны в инспекторе.",
            ),
          ),
          agent: "Review",
        },
        {
          ...message("card", copy("Sample data only. No files were changed.", "Демонстрационные данные, без записи на диск.")),
          agent: "Review",
          card: {
            title: copy("Review summary", "Итог ревью"),
            html: copy(
              "<p>The suggested wording is ready for review. The theme conflict is marked separately.</p>",
              "<p>Текст готов к просмотру. Конфликт в теме отмечен отдельно.</p>",
            ),
            actions: [
              {
                label: copy("Add a note", "Добавить заметку"),
                payload: copy("Check contrast in the light theme.", "Проверить контраст в светлой теме."),
              },
            ],
          },
        },
      ],
    };
    navigate(t.id);
    setThreads((all) => [t, ...all]);
  }

  const hasComposerDrafts = Object.values(drafts).some((text) => text.trim().length > 0);
  return {
    thread,
    threads,
    pinned,
    draft,
    setDraft,
    hasComposerDrafts,
    model,
    models,
    setModel: (name: string) => {
      if (models.includes(name)) setModelName(name);
    },
    newThread: () => navigate(null),
    openFolderHome: (project: string | null) => navigate(null, project),
    selectThread,
    openSessionThread,
    pinThread: (key: string) => setPinned((p) => (p.includes(key) ? p.filter((v) => v !== key) : [key, ...p])),
    canBack: history.at > 0,
    canForward: history.at < history.places.length - 1,
    goBack: () => travel(-1),
    goForward: () => travel(1),
    submit,
    stop: () => {
      if (id) stopThread(id);
    },
    stopThread,
    exampleThread,
  };
}
