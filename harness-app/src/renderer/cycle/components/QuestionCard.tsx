import { useState } from "react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";

export default function QuestionCard() {
  const { activeCycle, answerQuestion } = useCycle();
  const { t } = useI18n();
  const [selectedOption, setSelectedOption] = useState<string>("");
  const [freeText, setFreeText] = useState("");
  const [busy, setBusy] = useState(false);

  if (!activeCycle || activeCycle.pendingQuestions.length === 0) return null;
  const activeQ = activeCycle.pendingQuestions[0]!;
  const extraCount = activeCycle.pendingQuestions.length - 1;
  const chosen = selectedOption || activeQ.default || "";

  async function submitOption(optionId: string) {
    if (busy || !activeCycle) return;
    setBusy(true);
    try {
      if (await answerQuestion(activeCycle.cycle, activeQ.question_id, { optionId })) { setSelectedOption(""); setFreeText(""); }
    } finally {
      setBusy(false);
    }
  }

  async function submitText() {
    if (busy || !activeCycle || !freeText.trim()) return;
    setBusy(true);
    try {
      if (await answerQuestion(activeCycle.cycle, activeQ.question_id, { text: freeText.trim() })) { setSelectedOption(""); setFreeText(""); }
    } finally {
      setBusy(false);
    }
  }

  return (
    <section
      className="cy-card cy-question-card"
      role="region"
      aria-label={t("Owner question", "Вопрос владельцу")}
    >
      <header className="cy-card-head">
        <h3>{activeQ.text}</h3>
        {extraCount > 0 && (
          <span className="badge" data-testid="question-queue-badge">
            +{extraCount} more waiting
          </span>
        )}
      </header>
      {activeQ.why && <p className="ss-detail">{activeQ.why}</p>}
      {activeQ.options && activeQ.options.length > 0 && (
        <div className="cy-options">
          {activeQ.options.map((opt) => (
            <button
              key={opt.id}
              type="button"
              disabled={busy}
              aria-pressed={chosen === opt.id}
              data-default={activeQ.default === opt.id ? "true" : undefined}
              onClick={() => void submitOption(opt.id)}
            >
              <span>{opt.label}</span>
              {opt.description && <small> — {opt.description}</small>}
            </button>
          ))}
        </div>
      )}
      <div className="cy-row">
        <input
          type="text"
          aria-label={t("Custom answer", "Свой ответ")}
          placeholder={t("Or write a custom answer…", "Или введите свой ответ…")}
          value={freeText}
          onChange={(e) => setFreeText(e.currentTarget.value)}
        />
        <button type="button" disabled={busy || !freeText.trim()} onClick={() => void submitText()}>
          {t("Send answer", "Отправить ответ")}
        </button>
      </div>
    </section>
  );
}
