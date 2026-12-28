import { useEffect, useMemo, useRef, useState } from "react";
import { newId } from "../api/client";
import { copy, textFor, useI18n, type Copy, type Language } from "../i18n";
import type { AgentStatus, StudioMessage, StudioThread } from "./types";
import { createConversationPersistence, restoreConversation, type PersistenceIssue } from "./conversationPersistence";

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
const roles: readonly StudioMessage["role"][] = ["user", "assistant", "tool", "thought", "card"];
const agentStatuses: readonly AgentStatus[] = ["idle", "running", "waiting", "done", "failed", "stopped"];

function shape(value: unknown, required: readonly string[], optional: readonly string[] = []): value is Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const allowed = new Set([...required, ...optional]);
  return Object.keys(value).every(key => allowed.has(key))
    && required.every(key => Object.prototype.hasOwnProperty.call(value, key));
}

function localized(value: unknown): value is Copy {
  return typeof value === "string" || (shape(value, ["en", "ru"])
    && typeof value.en === "string" && typeof value.ru === "string");
}

function validCard(value: unknown): boolean {
  return shape(value, ["title", "html"], ["actions", "interactive", "requireHumanGesture"])
    && localized(value.title) && localized(value.html)
    && (value.actions === undefined || (Array.isArray(value.actions) && value.actions.every(action =>
      shape(action, ["label", "payload"], ["requiresHumanGesture"])
      && localized(action.label) && localized(action.payload)
      && (action.requiresHumanGesture === undefined || typeof action.requiresHumanGesture === "boolean"))))
    && (value.interactive === undefined || typeof value.interactive === "boolean")
    && (value.requireHumanGesture === undefined || typeof value.requireHumanGesture === "boolean");
}

function validMessage(value: unknown): value is StoredMessage {
  const suggestions = (entry: unknown) => shape(entry, ["label", "prompt"], ["description", "blocking"])
    && typeof entry.label === "string" && typeof entry.prompt === "string"
    && (entry.description === undefined || typeof entry.description === "string")
    && (entry.blocking === undefined || entry.blocking === false);
  return shape(value, ["id", "role", "text"], ["seconds", "agent", "card", "suggestions"])
    && typeof value.id === "string" && roles.includes(value.role as StudioMessage["role"]) && localized(value.text)
    && (value.seconds === undefined || (typeof value.seconds === "number" && Number.isFinite(value.seconds) && value.seconds >= 0))
    && (value.agent === undefined || typeof value.agent === "string")
    && (value.card === undefined || validCard(value.card))
    && (value.suggestions === undefined || (Array.isArray(value.suggestions) && value.suggestions.every(suggestions)));
}

function validThread(value: unknown): value is StoredThread {
  return shape(value, ["id", "title", "folderId", "updated", "running", "messages", "agents", "completed", "total"])
    && typeof value.id === "string" && localized(value.title)
    && (value.folderId === null || typeof value.folderId === "string")
    && typeof value.updated === "number" && Number.isFinite(value.updated) && value.updated >= 0
    && typeof value.running === "boolean"
    && Array.isArray(value.messages) && value.messages.every(validMessage)
    && Array.isArray(value.agents) && value.agents.every(agent => shape(agent, ["name", "status"])
      && typeof agent.name === "string" && agentStatuses.includes(agent.status as AgentStatus))
    && typeof value.completed === "number" && Number.isInteger(value.completed) && value.completed >= 0
    && typeof value.total === "number" && Number.isInteger(value.total) && value.total >= 0;
}

/** Current V1 always writes these four fields; unknown or partial objects are not accepted as conversations. */
function validatePersisted(value: unknown): PersistedConversations | null {
  if (!shape(value, ["stored", "pinned", "drafts", "model"])) return null;
  if (!Array.isArray(value.stored) || !value.stored.every(validThread)) return null;
  if (!Array.isArray(value.pinned) || value.pinned.some(pin => typeof pin !== "string")) return null;
  if (!value.drafts || typeof value.drafts !== "object" || Array.isArray(value.drafts)) return null;
  const draftEntries = Object.entries(value.drafts);
  if (draftEntries.some(([, text]) => typeof text !== "string")) return null;
  if (typeof value.model !== "string" || !models.includes(value.model)) return null;
  return {
    stored: value.stored.map(thread => ({ ...thread, running: false })), // interrupted runs do not resume on restore
    pinned: [...value.pinned] as string[],
    drafts: Object.fromEntries(draftEntries) as Record<string, string>,
    model: value.model,
  };
}

const emptyPersisted = (): PersistedConversations => ({ stored: [], pinned: [], drafts: {}, model: models[0]! });

function loadPersisted() {
  const restored = restoreConversation(CONV_STORAGE_KEY, validatePersisted);
  const data = restored.value ?? emptyPersisted();
  return {
    data,
    restoredValue: restored.status === "valid" ? restored.serialized : null,
    snapshot: JSON.stringify(data),
    status: restored.status,
    code: restored.code,
  };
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
  onPersistenceIssue: (issue: PersistenceIssue | null) => void = () => {},
) {
  const { language } = useI18n();
  const initial = useMemo(() => loadPersisted(), []);
  const [stored, setThreads] = useState<StoredThread[]>(() => initial.data.stored);
  const threads = useMemo(() => stored.map((t) => displayThread(t, language)), [stored, language]);
  const [pinned, setPinned] = useState<string[]>(() => initial.data.pinned);
  const [drafts, setDrafts] = useState<Record<string, string>>(() => initial.data.drafts);
  const [model, setModelName] = useState(() => initial.data.model);
  const [history, setHistory] = useState<{ places: Place[]; at: number }>({
    places: [{ thread: null, folder: folderId }],
    at: 0,
  });
  const timers = useRef(new Map<string, ReturnType<typeof setTimeout>>());
  const persistence = useRef<ReturnType<typeof createConversationPersistence> | null>(null);
  const issueListener = useRef(onPersistenceIssue);
  const dirty = useRef(false);
  issueListener.current = onPersistenceIssue;
  const serialized = useMemo(() => JSON.stringify({ stored, pinned, drafts, model }), [stored, pinned, drafts, model]);

  useEffect(() => {
    const active = timers.current;
    return () => {
      active.forEach(clearTimeout);
      active.clear();
    };
  }, []);

  useEffect(() => {
    if (initial.code) issueListener.current(initial.code);
    const writer = createConversationPersistence({
      key: CONV_STORAGE_KEY,
      restoredValue: initial.restoredValue,
      onIssueChange: issue => issueListener.current(issue),
    });
    persistence.current = writer;
    return () => {
      writer.dispose();
      if (persistence.current === writer) persistence.current = null;
    };
  }, []);

  useEffect(() => {
    // Restoration, including StrictMode and an invalid fallback, never counts as a user edit.
    if (!dirty.current && serialized === initial.snapshot) return;
    dirty.current = true;
    persistence.current?.schedule(serialized);
  }, [serialized, initial.snapshot]);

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
    persistenceRestore: { status: initial.status, code: initial.code },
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
