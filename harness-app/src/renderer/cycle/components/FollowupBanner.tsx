import { useState } from "react";
import { useI18n } from "../../i18n";
import type { PermissionMode } from "../../../shared/permissions";
import { useCycle } from "../store";

export default function FollowupBanner({
  folderToken,
  threadId,
  currentPermission = "ask",
}: {
  folderToken: string;
  threadId: string;
  currentPermission?: PermissionMode;
}) {
  const { followupsFor, unfreezeFollowups, reviewNextFollowup, midCycleLocked, draftOpen } = useCycle();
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
        {items.length > 0 && !frozen && !midCycleLocked && !draftOpen && <button type="button" onClick={() => reviewNextFollowup(folderToken, threadId, currentPermission)}>{t("Review next cycle", "Проверить следующий цикл")}</button>}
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
