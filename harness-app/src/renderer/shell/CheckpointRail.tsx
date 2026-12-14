import { useI18n } from "../i18n";
import type { StudioMessage } from "../studio/types";
import { buildCheckpoints, type Checkpoint, type CheckpointStatus } from "./checkpoints";

export interface CheckpointRailProps {
  points?: readonly Checkpoint[];
  messages?: readonly StudioMessage[];
  running?: boolean;
  rolledBackAfterId?: string | null;
  /** Index into the checkpoint list currently previewed, or null for the live view. */
  previewIndex: number | null;
  onPreview: (index: number | null) => void;
}

/** Vertical checkpoint scale with status dots. Read-only: selecting a step only previews it. */
export default function CheckpointRail({ points: providedPoints, messages, running, rolledBackAfterId, previewIndex, onPreview }: CheckpointRailProps) {
  const { t } = useI18n();
  const points = providedPoints ?? buildCheckpoints(messages ?? [], { running, rolledBackAfterId });
  if (points.length === 0) return null;
  const label: Record<CheckpointStatus, string> = {
    edits: t("edits", "правки"),
    readonly: t("read-only", "только чтение"),
    active: t("active", "активен"),
    rolledback: t("rolled back", "откачен"),
  };
  return (
    <nav className="hc-rail" aria-label={t("Checkpoint rail", "Шкала чекпоинтов")}>
      {points.map((p, i) => {
        const selected = previewIndex === i;
        return (
          <button
            key={p.messageId}
            type="button"
            className="hc-rail-dot"
            data-status={p.status}
            aria-pressed={selected}
            aria-label={`${t("Step", "Шаг")} ${i + 1}: ${p.title} (${label[p.status]})`}
            title={`${i + 1}. ${p.title} · ${label[p.status]}`}
            onClick={() => onPreview(selected ? null : i)}
          />
        );
      })}
      {previewIndex !== null && (
        <button type="button" className="hc-rail-exit" onClick={() => onPreview(null)}>
          {t("Back to live", "К текущему")}
        </button>
      )}
    </nav>
  );
}
