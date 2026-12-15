import { useState, type KeyboardEvent } from "react";
import { isTerminalCycle } from "../reducer";
import { useI18n } from "../../i18n";
import "./cycle.css";
import { buildSafeHunkSteerPayload, useOptionalCycle } from "../store";

export default function DiffHunkComments({
  relPath,
  lineNumber,
  onSteered,
}: {
  relPath: string;
  lineNumber: number;
  onSteered?: (payload: Record<string, unknown>) => void;
}) {
  const cycleCtx = useOptionalCycle();
  const activeCycle = cycleCtx?.activeCycle ?? null;
  const steerCycle = cycleCtx?.steerCycle;
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [comment, setComment] = useState("");

  const [sending, setSending] = useState(false);
  const real = cycleCtx?.engineMode === "real";
  if (real && (!activeCycle || isTerminalCycle(activeCycle.state) || ["starting", "recovering", "stopping"].includes(activeCycle.state))) return null;

  async function submit() {
    if (!comment.trim() || sending) return;
    const payload = buildSafeHunkSteerPayload({ relPath, line: lineNumber, comment });
    if (activeCycle && steerCycle) {
      if (real) {
        setSending(true);
        const ok = await steerCycle(activeCycle.cycle, String(payload["text"]));
        setSending(false);
        if (!ok) return;
      } else void steerCycle(activeCycle.cycle, String(payload["text"]));
    }
    onSteered?.(payload);
    setComment("");
    setOpen(false);
  }

  function onKey(e: KeyboardEvent<HTMLInputElement>) {
    if (e.key === "Escape") {
      e.preventDefault();
      setOpen(false);
      setComment("");
    } else if (e.key === "Enter" && !e.nativeEvent.isComposing) {
      e.preventDefault();
      submit();
    }
  }

  return (
    <div className="cy-hunk-comment">
      {!open ? (
        <button type="button" onClick={() => setOpen(true)}>
          {t(`Comment ${relPath}:${lineNumber}`, `Комментарий ${relPath}:${lineNumber}`)}
        </button>
      ) : (
        <div className="cy-row">
          <input
            type="text"
            aria-label={t(`Hunk comment for ${relPath}:${lineNumber}`, `Комментарий к строке ${relPath}:${lineNumber}`)}
            value={comment}
            disabled={sending}
            onChange={(e) => setComment(e.currentTarget.value)}
            onKeyDown={onKey}
          />
          <button type="button" disabled={!comment.trim() || sending} onClick={() => void submit()}>
            {t("Send steer", "Отправить уточнение")}
          </button>
          <button type="button" onClick={() => setOpen(false)}>
            {t("Cancel", "Отмена")}
          </button>
        </div>
      )}
    </div>
  );
}
