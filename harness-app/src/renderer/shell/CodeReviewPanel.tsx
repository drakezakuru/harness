import { memo, useMemo, useState } from "react";
import { useI18n } from "../i18n";
import type { ReviewerNote } from "./SwarmMonitorCard";

export type ReviewSlice = "uncommitted" | "last_commit" | "branch";
export type ReviewLens = "correctness" | "security" | "tests";

export interface CodeReviewPanelProps {
  findings: readonly ReviewerNote[];
  onFixSelected: (selected: ReviewerNote[], prompt: string) => void;
}

export function buildFixPrompt(selected: readonly ReviewerNote[]): string {
  const lines = selected.map((f, i) => `${i + 1}. [${f.tag}] ${f.path ? `${f.path}: ` : ""}${f.message}`);
  return `Fix the following review findings:\n${lines.join("\n")}`;
}

function lensMatches(note: ReviewerNote, lens: ReviewLens): boolean {
  if (lens === "security") return note.tag === "security";
  if (lens === "tests") return note.taxonomy === "environment" || /test/i.test(note.message);
  return note.tag === "bug" || note.tag === "architecture" || note.tag === "fyi";
}

export const CodeReviewPanel = memo(function CodeReviewPanel({ findings, onFixSelected }: CodeReviewPanelProps) {
  const { t } = useI18n();
  const [slice, setSlice] = useState<ReviewSlice>("uncommitted");
  const [lens, setLens] = useState<ReviewLens>("correctness");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());

  const filtered = useMemo(
    () => findings.filter((n) => lensMatches(n, lens)),
    [findings, lens],
  );

  const toggle = (id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const selectedItems = filtered.filter((f) => selectedIds.has(f.id));

  return (
    <section className="si-feature hc-code-review" aria-label={t("Code review", "Код-ревью")}>
      <div className="si-section-head">
        <h3>{t("Code review", "Код-ревью")}</h3>
        <div className="hc-review-slices" role="group" aria-label={t("Review slice", "Срез ревью")}>
          {(["uncommitted", "last_commit", "branch"] as const).map((s) => (
            <button
              key={s}
              type="button"
              className={`sq-btn sq-btn-s${slice === s ? " is-active" : ""}`}
              aria-pressed={slice === s}
              onClick={() => setSlice(s)}
            >
              {s === "uncommitted"
                ? t("Uncommitted", "Незакоммиченное")
                : s === "last_commit"
                  ? t("Last commit", "Последний коммит")
                  : t("Branch", "Ветка")}
            </button>
          ))}
        </div>
      </div>

      <div className="hc-review-lenses" role="group" aria-label={t("Review lenses", "Линзы ревью")}>
        {(["correctness", "security", "tests"] as const).map((l) => (
          <button
            key={l}
            type="button"
            className={`sq-chip${lens === l ? " is-active" : ""}`}
            aria-pressed={lens === l}
            onClick={() => setLens(l)}
          >
            {l === "correctness"
              ? t("Correctness", "Корректность")
              : l === "security"
                ? t("Security", "Безопасность")
                : t("Tests", "Тесты")}
          </button>
        ))}
      </div>

      {filtered.length === 0 ? (
        <p className="si-caption">{t("No findings for this lens.", "Нет замечаний по этой линзе.")}</p>
      ) : (
        <ul className="si-cycle-files hc-review-list">
          {filtered.map((item) => (
            <li key={item.id}>
              <label>
                <input
                  type="checkbox"
                  checked={selectedIds.has(item.id)}
                  onChange={() => toggle(item.id)}
                />
                <span className="hc-review-tag">{item.tag}</span>
                {item.path && <code>{item.path}</code>}
                <span>{item.message}</span>
              </label>
            </li>
          ))}
        </ul>
      )}

      <div className="hc-review-actions">
        <button
          type="button"
          className="sq-btn sq-btn-s"
          disabled={selectedItems.length === 0}
          onClick={() => onFixSelected(selectedItems, buildFixPrompt(selectedItems))}
        >
          {t(
            `Fix selected (${selectedItems.length})`,
            `Исправить выбранные (${selectedItems.length})`,
          )}
        </button>
      </div>
    </section>
  );
});

export default CodeReviewPanel;
