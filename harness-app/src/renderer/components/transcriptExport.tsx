import { useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { FileText } from "lucide-react";
import { useI18n } from "../i18n";
import type { StudioThread } from "../studio/types";
import { downloadTranscript, transcriptText } from "../studio/transcript";
import "./transcriptExport.css";

function CopyTranscript({ text, native, close }: { text: string; native: boolean; close: () => void }) {
  const { t } = useI18n(), id = useId();
  const dialog = useRef<HTMLDialogElement>(null), manual = useRef<HTMLTextAreaElement>(null);
  const [feedback, setFeedback] = useState<"copying" | "copied" | "manual" | "denied" | null>(null);
  const selecting = feedback === "manual" || feedback === "denied";
  useLayoutEffect(() => {
    const el = dialog.current!, opener = document.activeElement;
    if (el.showModal) el.showModal(); else el.open = true;
    return () => {
      if (el.close) el.close(); else el.open = false;
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true });
    };
  }, []);
  useLayoutEffect(() => {
    if (selecting) { manual.current?.focus(); manual.current?.select(); }
  }, [selecting]);
  async function copyText() {
    if (feedback === "copying") return;
    setFeedback("copying");
    let result: "copied" | "denied";
    try { await navigator.clipboard.writeText(text); result = "copied"; }
    catch { result = "denied"; }
    // Manual selection stays in place even if a permission prompt resolves later.
    setFeedback(current => current === "copying" ? result : current);
  }
  return createPortal(<dialog ref={dialog} className="hc-export" aria-modal="true" aria-labelledby={id} aria-describedby={`${id}-hint`}
    onCancel={e => { e.preventDefault(); close(); }} onKeyDown={e => {
      e.stopPropagation(); // Keep the shell's shortcuts out of the modal; leave native copy and Tab alone.
      if (e.key === "Escape" && !e.nativeEvent.isComposing) { e.preventDefault(); close(); }
    }}>
    <h2 id={id}>{t("Current transcript", "Текущая переписка")}</h2>
    <p id={`${id}-hint`}>{native
      ? t("File downloads are available in the browser. In this window, copy the transcript and paste it into a .txt file.", "Файлы можно скачать в браузере. В этом окне скопируйте переписку и вставьте её в файл .txt.")
      : t("The download could not start. Copy the transcript and paste it into a text file.", "Не удалось начать загрузку. Скопируйте переписку и вставьте её в текстовый файл.")}</p>
    <p role="status">{feedback === "copying" ? t("Copying…", "Копирование…") : feedback === "copied" ? t("Copied.", "Скопировано.")
      : feedback === "denied" ? t("Clipboard unavailable. Copy the selected text manually.", "Буфер обмена недоступен. Скопируйте выделенный текст вручную.")
      : selecting ? t("Copy the selected text manually.", "Скопируйте выделенный текст вручную.") : null}</p>
    {selecting && <textarea ref={manual} readOnly value={text} aria-label={t("Transcript text", "Текст переписки")} />}
    <div className="hc-export-actions">
      {!selecting && <><button type="button" aria-disabled={feedback === "copying" || undefined} onClick={copyText}>{t("Copy transcript", "Скопировать переписку")}</button>
        <button type="button" onClick={() => setFeedback("manual")}>{t("Select text manually", "Выделить текст вручную")}</button></>}
      <button type="button" onClick={close}>{t("Close", "Закрыть")}</button>
    </div>
  </dialog>, document.body);
}

export default function TranscriptExport({ thread, native, menuAction, open }: { thread: StudioThread; native: boolean; menuAction: (run: () => void) => void; open?: boolean }) {
  const { t, language } = useI18n();
  const [snapshot, setSnapshot] = useState<string | null>(null);
  const hint = native ? t("Copy the current conversation as plain text", "Скопировать текущую переписку как текст")
    : t("Download the current conversation as plain text", "Скачать текущую переписку как текст");
  const trigger = <button type="button" title={hint} aria-description={hint} onClick={() => menuAction(() => {
    const text = transcriptText(thread, language);
    if (native || !downloadTranscript(text, thread.title)) setSnapshot(text);
  })}><FileText size={15} aria-hidden="true" />{t("Save transcript (.txt)", "Сохранить переписку (.txt)")}</button>;
  // With `open`, the header keeps this component mounted while its Share popover is closed,
  // so the CopyTranscript dialog opened from it survives the popover dismissal.
  return <>
    {open === undefined ? trigger
      : open && <div className="sq-popover hc-popover-down hc-menu" role="menu" aria-label={t("Share", "Поделиться")}>{trigger}</div>}
    {snapshot !== null && <CopyTranscript text={snapshot} native={native} close={() => setSnapshot(null)} />}
  </>;
}
