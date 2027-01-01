import { useEffect, useState } from "react";
import Icon from "../../components/icons";
import DecisionCard from "../../shell/DecisionCard";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";

/**
 * Owner question as a decision card in the composer area (W046-09, mock-up `ask`):
 * a tag (the `why` of the question), numbered options with explanations, «Свой ответ…», `‹1/2›` paging,
 * «Пропустить / Продолжить». Answers go through the existing `cycle.answer` IPC.
 * «Пропустить» only hides the question in this window — nothing is sent to the engine; the card comes
 * back when the question is still pending after the next pending-item change.
 */
export default function QuestionCard() {
  const { activeCycle, answerQuestion } = useCycle();
  const { t } = useI18n();
  const [busy, setBusy] = useState(false);
  const [page, setPage] = useState(0);
  const [skipped, setSkipped] = useState<string[]>([]);

  const firstId = activeCycle?.pendingQuestions[0]?.question_id ?? null;
  useEffect(() => { setPage(0); setSkipped([]); }, [firstId]);

  if (!activeCycle || activeCycle.pendingQuestions.length === 0) return null;
  const pending = activeCycle.pendingQuestions;
  const visible = pending.filter((q) => !skipped.includes(q.question_id));
  if (visible.length === 0) return null;
  const index = Math.min(page, visible.length - 1);
  const activeQ = visible[index]!;

  async function answer(ans: { optionId?: string; text?: string }): Promise<boolean> {
    if (busy || !activeCycle) return false;
    setBusy(true);
    try { return await answerQuestion(activeCycle.cycle, activeQ.question_id, ans); }
    finally { setBusy(false); }
  }

  const noOptions = !activeQ.options || activeQ.options.length === 0;
  const questionOptions: { id: string; label: string; description?: string }[] = noOptions ? [] : activeQ.options!.map((opt) => ({ id: opt.id, label: opt.label, description: opt.description }));
  return <DecisionCard<string>
    key={`${activeCycle.cycle}:${activeQ.question_id}`}
    label={t("Owner question", "Вопрос владельцу")}
    tag={activeQ.why || t("Question", "Вопрос")}
    title={activeQ.text}
    pager={visible.length > 1 ? {
      index, total: visible.length,
      onPrev: () => setPage((index - 1 + visible.length) % visible.length),
      onNext: () => setPage((index + 1) % visible.length),
    } : undefined}
    options={questionOptions}
    initial={noOptions ? null : activeQ.default ?? null}
    onPick={(optionId) => answer({ optionId })}
    free={{ placeholder: t("Custom answer…", "Свой ответ…"), submit: (text) => answer({ text }) }}
    hint={<><Icon name="q" size={13} /> {t("Tab and arrow keys — choose, Enter — answer", "Tab и стрелки — выбор, Enter — ответить")}</>}
    secondary={{ label: t("Dismiss", "Пропустить"), run: () => setSkipped((list) => [...list, activeQ.question_id]) }}
    primary={{ label: t("Continue", "Продолжить"), freeLabel: t("Send answer", "Отправить ответ") }}
    busy={busy}
  />;
}
