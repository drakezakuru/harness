import { ArrowUpRight } from "lucide-react";
import { useI18n } from "../i18n";

export interface SuggestionChip {
  label: string;
  description?: string;
  prompt: string;
  blocking?: false;
}

export const MAX_SUGGESTION_CHIPS = 2;

export function normalizeSuggestionChips(
  chips: readonly SuggestionChip[] | undefined | null,
): SuggestionChip[] {
  if (!chips || chips.length === 0) return [];
  const valid: SuggestionChip[] = [];
  for (const chip of chips) {
    const label = chip.label?.trim() ?? "";
    const prompt = chip.prompt?.trim() ?? "";
    if (!label || !prompt) continue;
    const description = chip.description?.trim() || undefined;
    valid.push({ label, description, prompt, blocking: false });
    if (valid.length >= MAX_SUGGESTION_CHIPS) break;
  }
  return valid;
}

/**
 * H08-S02-08: Non-blocking (blocking: false) next-action suggestion chips rendered after finish.
 * Never blocks or disables the main chat composer input.
 */
export function SuggestionChips({
  chips,
  onSelect,
  disabled = false,
}: {
  chips: readonly SuggestionChip[];
  onSelect: (prompt: string, chip: SuggestionChip) => void;
  disabled?: boolean;
}) {
  const { t } = useI18n();
  const items = normalizeSuggestionChips(chips);
  if (items.length === 0) return null;

  return (
    <div
      className="hc-suggestions"
      role="group"
      aria-label={t("Suggested next actions", "Предложенные следующие шаги")}
      data-blocking="false"
    >
      {items.map((chip, idx) => (
        <button
          key={`${idx}:${chip.label}`}
          type="button"
          className="hc-suggestion-chip"
          disabled={disabled}
          title={chip.description || chip.prompt}
          onClick={() => onSelect(chip.prompt, chip)}
        >
          <span className="hc-suggestion-body">
            <strong>{chip.label}</strong>
            {chip.description && <small>{chip.description}</small>}
          </span>
          <ArrowUpRight size={13} aria-hidden="true" />
        </button>
      ))}
    </div>
  );
}

export default SuggestionChips;
