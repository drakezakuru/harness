import { useEffect, useRef, useState } from "react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import type { FollowupTask } from "../types";

function FollowupRow({
  item,
  onEdit,
  onCancel,
}: {
  item: FollowupTask;
  onEdit: (goal: string, originalGoal: string) => boolean;
  onCancel: () => boolean;
}) {
  const { t } = useI18n();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(item.goal);
  const [originalGoal, setOriginalGoal] = useState(item.goal);
  const [saveFailed, setSaveFailed] = useState(false);
  const editor = useRef<HTMLTextAreaElement>(null);

  // Focus only follows an explicit Edit click, never an async queue refresh.
  useEffect(() => {
    if (editing) editor.current?.focus();
  }, [editing]);

  function beginEdit() {
    setDraft(item.goal);
    setOriginalGoal(item.goal);
    setSaveFailed(false);
    setEditing(true);
  }

  function discardEdit() {
    setEditing(false);
    setSaveFailed(false);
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
            } else {
              // Keep authored input visible; a stale save must not overwrite or submit anything.
              setSaveFailed(true);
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
 * Queued follow-ups of a task. «Next» hands the goal to the composer (W046-05: no form — Enter starts it).
 * Edit/cancel are local pending-row actions; they never start, steer, or change permissions of a cycle.
 * The banner stays studio-free; the composer consumes `composerRequest` into its draft only after Next.
 */
export default function FollowupBanner({ folderToken, threadId }: { folderToken: string; threadId: string }) {
  const {
    followupsFor,
    editFollowup,
    cancelFollowup,
    unfreezeFollowups,
    popNextFollowup,
    requestComposerText,
    midCycleLocked,
  } = useCycle();
  const { t } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const { items, frozen } = followupsFor(folderToken, threadId);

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
          <button type="button" onClick={() => { const next = popNextFollowup(folderToken, threadId); if (next !== null) requestComposerText(next); }}>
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
      {expanded && (
        <ul>
          {items.map((item) => (
            <FollowupRow
              key={`${folderToken}:${threadId}:${item.id}`}
              item={item}
              onEdit={(goal, originalGoal) => editFollowup(folderToken, threadId, item.id, goal, originalGoal)}
              onCancel={() => cancelFollowup(folderToken, threadId, item.id)}
            />
          ))}
        </ul>
      )}
    </div>
  );
}
