import { useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { Layers } from "lucide-react";
import { useOptionalCycle } from "../cycle/store";
import { useI18n } from "../i18n";
import { useOptionalStudio, type ConversationTabKey } from "../studio";
import {
  buildConversationSnapshot,
  CONVERSATION_TAB_KEYS,
  conversationTabLabel,
  normalizeSnapshot,
  type ConversationTabsSnapshot,
} from "./conversationTabs";

export interface ConversationTabsPanelProps {
  snapshot?: ConversationTabsSnapshot | null;
  initialTab?: ConversationTabKey;
}

/** Read-only conversation inspection tabs (`S134-15`). Renders plain text only. */
export default function ConversationTabsPanel({
  snapshot,
  initialTab = "files",
}: ConversationTabsPanelProps) {
  const { t, language } = useI18n();
  const studio = useOptionalStudio();
  const cycle = useOptionalCycle();
  const uid = useId();
  const [active, setActive] = useState<ConversationTabKey>(initialTab);
  const tabRefs = useRef(new Map<ConversationTabKey, HTMLButtonElement>());

  const data = useMemo(() => {
    if (snapshot !== undefined) return normalizeSnapshot(snapshot);
    return buildConversationSnapshot({
      thread: studio?.thread,
      diffs: studio?.diffs,
      diffOrigin: studio?.diffOrigin,
      stagingId: studio?.stagingId,
      rollbackId: studio?.rollbackId,
      folderId: studio?.folderId,
      folderName: studio?.folderName,
      native: studio?.native,
      info: studio?.info,
      model: studio?.model,
      permissionMode: studio?.permissionMode,
      resources: studio?.resources,
      activeCycle: cycle?.activeCycle,
      language,
      t,
    });
  }, [
    snapshot,
    studio?.thread,
    studio?.diffs,
    studio?.diffOrigin,
    studio?.stagingId,
    studio?.rollbackId,
    studio?.folderId,
    studio?.folderName,
    studio?.native,
    studio?.info,
    studio?.model,
    studio?.permissionMode,
    studio?.resources,
    cycle?.activeCycle,
    language,
    t,
  ]);

  function selectTab(key: ConversationTabKey, focusTab: boolean) {
    setActive(key);
    if (!focusTab) return;
    const target = tabRefs.current.get(key);
    target?.focus({ preventScroll: true });
    target?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  }

  function handleTabKeyDown(e: KeyboardEvent<HTMLButtonElement>, index: number) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const total = CONVERSATION_TAB_KEYS.length;
    let nextIndex: number | null = null;
    if (e.key === "ArrowRight") nextIndex = (index + 1) % total;
    else if (e.key === "ArrowLeft") nextIndex = (index - 1 + total) % total;
    else if (e.key === "Home") nextIndex = 0;
    else if (e.key === "End") nextIndex = total - 1;
    if (nextIndex === null) return;
    e.preventDefault();
    const nextKey = CONVERSATION_TAB_KEYS[nextIndex]!;
    selectTab(nextKey, true);
  }

  const heading = t("Conversation materials", "Материалы разговора");
  const emptyText = t("No data in this snapshot.", "В сводке нет данных.");

  return (
    <section className="si-view ct-panel" aria-label={heading}>
      <div className="si-kicker">
        <Layers size={14} aria-hidden="true" />
        {t("READ-ONLY SNAPSHOT", "СНИМОК · ТОЛЬКО ЧТЕНИЕ")}
      </div>
      <div className="si-row">
        <h2>{heading}</h2>
        <span className="si-badge si-push">{t("Read-only", "Только чтение")}</span>
      </div>
      <p className="si-lead">
        {t(
          "Read-only inspection of the local conversation snapshot.",
          "Просмотр материалов локального разговора только для чтения.",
        )}
      </p>
      <div className="ct-tablist" role="tablist" aria-label={heading}>
        {CONVERSATION_TAB_KEYS.map((key, index) => {
          const isSelected = active === key;
          const label = conversationTabLabel(key, t);
          const tabId = `${uid}-${key}-tab`;
          const panelId = `${uid}-${key}`;
          return (
            <button
              key={key}
              ref={el => {
                if (el) tabRefs.current.set(key, el);
                else tabRefs.current.delete(key);
              }}
              id={tabId}
              type="button"
              role="tab"
              className="ct-tab"
              aria-controls={panelId}
              aria-selected={isSelected}
              tabIndex={isSelected ? 0 : -1}
              title={label}
              onClick={() => selectTab(key, true)}
              onKeyDown={e => handleTabKeyDown(e, index)}
            >
              {label}
            </button>
          );
        })}
      </div>
      {CONVERSATION_TAB_KEYS.map(key => {
        const isSelected = active === key;
        const tabId = `${uid}-${key}-tab`;
        const panelId = `${uid}-${key}`;
        const items = data[key];
        return (
          <section
            key={key}
            id={panelId}
            role="tabpanel"
            className="ct-tabpanel"
            tabIndex={0}
            aria-labelledby={tabId}
            hidden={!isSelected}
          >
            {items.length > 0 ? (
              <ul className="ct-list">
                {items.map((line, i) => (
                  <li key={i}>{line}</li>
                ))}
              </ul>
            ) : (
              <p className="si-caption ct-empty">{emptyText}</p>
            )}
          </section>
        );
      })}
    </section>
  );
}
