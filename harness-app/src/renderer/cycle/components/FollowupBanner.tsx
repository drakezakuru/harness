import { useCallback, useEffect, useRef, useState } from "react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import type { FollowupTask } from "../types";

type RowEditState = "editing" | "failed";

function FollowupRow({
  item,
  onEdit,
  onCancel,
  onEditingStateChange,
}: {
  item: FollowupTask;
  onEdit: (goal: string, originalGoal: string) => boolean;
  onCancel: () => boolean;
  onEditingStateChange: (state: RowEditState | "idle") => void;
}) {
  const { t } = useI18n();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(item.goal);
  const [originalGoal, setOriginalGoal] = useState(item.goal);
  const [saveFailed, setSaveFailed] = useState(false);
  const editor = useRef<HTMLTextAreaElement>(null);
  const editingStateRef = useRef(onEditingStateChange);
  editingStateRef.current = onEditingStateChange;

  // Focus only follows an explicit Edit click, never an async queue refresh.
  useEffect(() => {
    if (editing) editor.current?.focus();
  }, [editing]);

  // A row removed/re-keyed while editing must not leave Next blocked by a stale per-row flag.
  useEffect(() => () => { editingStateRef.current("idle"); }, []);

  function beginEdit() {
    setDraft(item.goal);
    setOriginalGoal(item.goal);
    setSaveFailed(false);
    setEditing(true);
    editingStateRef.current("editing");
  }

  function discardEdit() {
    setEditing(false);
    setSaveFailed(false);
    editingStateRef.current("idle");
  }

  return (
    <li>
      {editing ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (onEdit(draft, originalGoal)) {
              setEditing(false);
              setSaveFailed(false);
              editingStateRef.current("idle");
            } else {
              // Keep authored input visible; a stale save must not overwrite or submit anything.
              setSaveFailed(true);
              editingStateRef.current("failed");
            }
          }}
        >
          <textarea
            ref={editor}
            aria-label={t("Queued follow-up text", "Текст задачи в очереди")}
            aria-invalid={saveFailed}
            rows={3}
            value={draft}
            onChange={(event) => {
              setDraft(event.currentTarget.value);
              setSaveFailed(false);
              editingStateRef.current("editing");
            }}
            onKeyDown={(event) => {
              if (event.key === "Escape") {
                event.preventDefault();
                event.stopPropagation();
                discardEdit();
              }
            }}
          />
          <div className="cy-row">
            <button type="submit">{t("Save edit", "Сохранить")}</button>
            <button type="button" onClick={discardEdit}>
              {t("Discard editing", "Отменить редактирование")}
            </button>
          </div>
          {saveFailed && (
            <p role="alert">
              {t(
                "Edit not saved. Check the text or reopen the editor if this queued follow-up changed.",
                "Изменение не сохранено. Проверьте текст или откройте редактор заново, если задача изменилась.",
              )}
            </p>
          )}
        </form>
      ) : (
        <>
          <span>{item.goal}</span>
          <div className="cy-row">
            <button type="button" onClick={beginEdit}>
              {t("Edit follow-up", "Изменить задачу")}
            </button>
            <button type="button" onClick={onCancel}>
              {t("Cancel follow-up", "Убрать из очереди")}
            </button>
          </div>
        </>
      )}
    </li>
  );
}

/**
 * Queued follow-ups of a task. «Next» asks the mounted composer for this exact target to claim the
 * next row; the row stays queued until the composer verifies and returns a single-use receipt.
 * Edit/cancel are local pending-row actions; they never start, steer, or change permissions of a cycle.
 * The banner stays studio-free; the composer consumes `followupHandoff` through its registered endpoint.
 */
export default function FollowupBanner({ folderToken, threadId }: { folderToken: string; threadId: string }) {
  const {
    followupsFor,
    editFollowup,
    cancelFollowup,
    unfreezeFollowups,
    claimNextFollowup,
    followupHandoff,
    midCycleLocked,
  } = useCycle();
  const { t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const [claimRefused, setClaimRefused] = useState(false);
  const [rowEditStates, setRowEditStates] = useState<Record<string, RowEditState>>({});
  useEffect(() => { setClaimRefused(false); }, [folderToken, threadId]);
  const setRowEditState = useCallback((id: string, state: RowEditState | "idle") => {
    setRowEditStates((prev) => {
      if (state === "idle") {
        if (!(id in prev)) return prev;
        const next = { ...prev };
        delete next[id];
        return next;
      }
      if (prev[id] === state) return prev;
      return { ...prev, [id]: state };
    });
  }, []);
  const { items, frozen } = followupsFor(folderToken, threadId);
  const editingOpen = Object.keys(rowEditStates).length > 0;
  const saveFailedOpen = Object.values(rowEditStates).includes("failed");
  const handoffPending = followupHandoff !== null;

  if (items.length === 0 && !frozen) return null;

  return (
    <div className="cy-followup-banner" role="region" aria-label={t("Follow-up queue", "Очередь задач")}>
      <div className="cy-row">
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((v) => !v)}
        >
          {t(`Queued follow-ups (${items.length})`, `В очереди (${items.length})`)}
        </button>
        {items.length > 0 && !frozen && !midCycleLocked && (
          <button
            type="button"
            disabled={editingOpen || handoffPending}
            onClick={() => {
              if (editingOpen) return;
              setClaimRefused(claimNextFollowup(folderToken, threadId) === null);
            }}
          >
            {t("Next in composer", "Следующий в поле ввода")}
          </button>
        )}
        {frozen && (
          <>
            <span className="badge" data-testid="followup-frozen-badge">
              {t("Queue frozen", "Очередь заморожена")}
            </span>
            <button type="button" onClick={() => unfreezeFollowups(folderToken, threadId)}>
              {t("Resume queue", "Разморозить")}
            </button>
          </>
        )}
      </div>
      {editingOpen && (
        <p role={saveFailedOpen ? "status" : "alert"} data-error-code="followup_editing">
          {t(
            "Finish or discard the queued follow-up edit before using Next in composer.",
            "Завершите или отмените редактирование задачи в очереди, прежде чем использовать «Следующий в поле ввода».",
          )}
        </p>
      )}
      {claimRefused && (
        <p role="alert" data-error-code="followup_claim_refused">
          {t(
            "Next was not handed off. Check that the composer is open for this task and the queue is not locked.",
            "Не удалось передать задачу в поле ввода. Проверьте, что поле ввода открыто для этой задачи и очередь не заблокирована.",
          )}
        </p>
      )}
      {expanded && (
        <ul>
          {items.map((item) => (
            <FollowupRow
              key={`${folderToken}:${threadId}:${item.id}`}
              item={item}
              onEdit={(goal, originalGoal) => editFollowup(folderToken, threadId, item.id, goal, originalGoal)}
              onCancel={() => cancelFollowup(folderToken, threadId, item.id)}
              onEditingStateChange={(state) => setRowEditState(item.id, state)}
            />
          ))}
        </ul>
      )}
    </div>
  );
}
