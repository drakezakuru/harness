import { memo, useMemo } from "react";
import { sanitizeCardHtml } from "./cardHtml";
import { parseUiCardPayload, type UiCardAction } from "./uiCardSchema";

export const UiCardBlock = memo(function UiCardBlock({
  payload,
  onAction,
}: {
  payload: unknown;
  onAction?: (action: UiCardAction) => void;
}) {
  const card = useMemo(() => parseUiCardPayload(payload), [payload]);
  const sanitizedHtml = useMemo(
    () => (card?.html ? sanitizeCardHtml(card.html, false) : ""),
    [card?.html],
  );
  if (!card) return null;
  const metricEntries = Object.entries(card.metrics);

  return (
    <section className="hc-ui-card" data-ui-card={card.title} aria-label={card.title}>
      <h4 className="hc-ui-card-title">{card.title}</h4>
      {card.summary && <p className="hc-ui-card-summary">{card.summary}</p>}
      {metricEntries.length > 0 && (
        <dl className="hc-ui-card-metrics">
          {metricEntries.map(([k, v]) => (
            <div key={k} className="hc-ui-card-metric">
              <dt>{k}</dt>
              <dd>{String(v)}</dd>
            </div>
          ))}
        </dl>
      )}
      {sanitizedHtml && (
        <div
          className="hc-ui-card-html"
          dangerouslySetInnerHTML={{ __html: sanitizedHtml }}
        />
      )}
      {card.actions.length > 0 && (
        <div className="hc-ui-card-actions">
          {card.actions.map((action) => (
            <button
              key={action.id}
              type="button"
              className="sq-btn sq-btn-s"
              onClick={() => onAction?.(action)}
            >
              {action.label}
            </button>
          ))}
        </div>
      )}
    </section>
  );
});

export default UiCardBlock;
