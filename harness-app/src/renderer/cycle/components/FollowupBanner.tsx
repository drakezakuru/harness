import { useState } from "react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";

/**
 * Queued follow-ups of a task. «Next» hands the goal to the composer (W046-05: no form — Enter starts it).
 * The banner stays studio-free; the composer consumes `composerRequest` into its draft.
 */
export default function FollowupBanner({ folderToken, threadId }: { folderToken: string; threadId: string }) {
  const { followupsFor, unfreezeFollowups, popNextFollowup, requestComposerText, midCycleLocked } = useCycle();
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
            <li key={item.id}>{item.goal}</li>
          ))}
        </ul>
      )}
    </div>
  );
}
