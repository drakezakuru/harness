import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import { MessageCircleQuestion, X } from "lucide-react";
import { useI18n, type Language } from "../i18n";
import { useEscapeLayer } from "../shell/escapeLayers";

export interface BtwSideAnswer {
  id: string;
  question: string;
  answer: string;
  createdAt: number;
}

/**
 * H08-S01-11 + H08-S04-16: parse `/btw <question>` slash command.
 * Returns trimmed question text (or "" for bare `/btw`), or `null` if not a `/btw` command.
 */
export function parseBtwCommand(input: string): string | null {
  const trimmed = input.trim();
  const match = /^\/btw(?:\s+([\s\S]+))?$/i.exec(trimmed);
  if (!match) return null;
  return (match[1] ?? "").trim();
}

export function buildLocalBtwAnswer(question: string, language: Language): string {
  if (!question.trim()) {
    return language === "ru"
      ? "Введите вопрос после /btw, чтобы получить быстрый временный ответ без добавления в историю треда."
      : "Type a question after /btw to get a quick ephemeral side answer without adding it to the thread history.";
  }
  return language === "ru"
    ? `Временный побочный ответ для «${question}». Это сообщение не добавлено в основной диалог.`
    : `Ephemeral side answer for "${question}". This exchange is not added to the main conversation transcript.`;
}

export interface BtwContextValue {
  entry: BtwSideAnswer | null;
  ask: (question: string, answerOverride?: string) => void;
  close: () => void;
}

const BtwContext = createContext<BtwContextValue | null>(null);

let btwSeq = 0;

export function BtwProvider({
  children,
  resolveAnswer,
}: {
  children: ReactNode;
  resolveAnswer?: (question: string, language: Language) => string;
}) {
  const { language } = useI18n();
  const [entry, setEntry] = useState<BtwSideAnswer | null>(null);

  const ask = useCallback(
    (question: string, answerOverride?: string) => {
      const cleanQuestion = question.trim();
      const answer =
        answerOverride !== undefined
          ? answerOverride
          : resolveAnswer
            ? resolveAnswer(cleanQuestion, language)
            : buildLocalBtwAnswer(cleanQuestion, language);
      btwSeq += 1;
      setEntry({
        id: `btw-${btwSeq}`,
        question: cleanQuestion || "/btw",
        answer,
        createdAt: Date.now(),
      });
    },
    [language, resolveAnswer],
  );

  const close = useCallback(() => setEntry(null), []);
  const value = useMemo(() => ({ entry, ask, close }), [entry, ask, close]);

  return <BtwContext.Provider value={value}>{children}</BtwContext.Provider>;
}

export function useOptionalBtw(): BtwContextValue | null {
  return useContext(BtwContext);
}

/**
 * Ephemeral `/btw` side-question popover that integrates with the EscapeLayerStack
 * and never appends to the main conversation transcript.
 */
export function BtwPopover({
  entry,
  onClose,
}: {
  entry: BtwSideAnswer | null;
  onClose: () => void;
}) {
  const { t } = useI18n();
  useEscapeLayer("btw-popover", Boolean(entry), onClose);

  if (!entry) return null;

  return (
    <aside
      className="hc-btw-popover"
      role="complementary"
      aria-label={t("Side question (/btw)", "Побочный вопрос (/btw)")}
      data-ephemeral="true"
    >
      <header className="hc-btw-header">
        <span className="hc-btw-badge">
          <MessageCircleQuestion size={14} aria-hidden="true" />
          <strong>/btw</strong>
        </span>
        <span className="hc-btw-meta">
          {t(
            "Ephemeral — not added to conversation history",
            "Временный ответ — не добавляется в историю чата",
          )}
        </span>
        <button
          type="button"
          className="hc-btw-close"
          aria-label={t("Close side answer", "Закрыть побочный ответ")}
          title={t("Close (Esc)", "Закрыть (Esc)")}
          onClick={onClose}
        >
          <X size={14} aria-hidden="true" />
        </button>
      </header>
      <p className="hc-btw-question">{entry.question}</p>
      <p className="hc-btw-answer">{entry.answer}</p>
    </aside>
  );
}

export default BtwPopover;
