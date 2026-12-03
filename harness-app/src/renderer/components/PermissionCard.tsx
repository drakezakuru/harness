import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { ArrowUp, Check, GitCompare, ShieldQuestion, X } from "lucide-react";
import type { useStudio } from "../studio";
import { useI18n } from "../i18n";
import { useBeforeLeave } from "../studio/useBeforeLeave";

type Approval = NonNullable<ReturnType<typeof useStudio>["approval"]>;
export function PermissionCard({ approval, decide, steer }: { approval: Approval; decide: (allow: boolean) => void; steer: (s: string) => void }) {
  const { t } = useI18n();
  const heading = useId(), hint = useId(), [instead, setInstead] = useState("");
  useBeforeLeave(instead.trim().length > 0);
  const alternativeTooLong = instead.trim().length > 20000;
  const group = useRef<HTMLElement>(null);
  // Dialog cleanup restores focus first. The request itself, not Allow, is the
  // starting point: a stray Enter cannot authorize anything.
  useEffect(() => { group.current?.focus({ preventScroll: true }); }, []);
  const allow = useRef<HTMLButtonElement>(null), inspect = useRef<HTMLButtonElement>(null);
  const deny = useRef<HTMLButtonElement>(null), alternative = useRef<HTMLInputElement>(null);
  function sendAlternative() {
    const text = instead.trim(); if (!text || alternativeTooLong) return;
    // An alternative is a refusal of this request, never an implicit approval.
    decide(false); steer(text); setInstead("");
  }
  function shortcuts(e: KeyboardEvent<HTMLElement>) {
    if (e.defaultPrevented || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey || e.nativeEvent.isComposing) return;
    const target = e.target as HTMLElement;
    if (target.closest("input,textarea,select,[contenteditable]:not([contenteditable=false])")) return;
    if (e.repeat) { if (e.key === "Enter") e.preventDefault(); return; }
    const options = [allow.current, inspect.current, deny.current, alternative.current];
    if (/^[1-4]$/.test(e.key)) {
      const option = options[Number(e.key) - 1];
      if (option && !option.disabled) { e.preventDefault(); option.focus(); }
    } else if (e.key === "Enter" && target instanceof HTMLButtonElement) {
      e.preventDefault(); target.click();
    }
  }
  return <section ref={group} className="hc-permission" role="group" aria-labelledby={heading} aria-describedby={hint} tabIndex={0} onKeyDown={shortcuts}>
    <div className="hc-permission-heading"><ShieldQuestion size={19} aria-hidden="true" /><div><span className="hc-kicker">{t("Permission requested", "Требуется разрешение")}</span><h3 id={heading}>{approval.title}</h3></div></div>
    <p>{approval.detail}</p>
    <div className="hc-permission-options">
      <button type="button" ref={allow} onClick={() => decide(true)}><kbd>1</kbd><Check size={14} />{t("Allow", "Разрешить")}</button>
      <button type="button" ref={inspect} disabled={!approval.inspect} onClick={approval.inspect}><kbd>2</kbd><GitCompare size={14} />{t("Inspect Diff", "Посмотреть изменения")}</button>
      <button type="button" ref={deny} onClick={() => decide(false)}><kbd>3</kbd><X size={14} />{t("Deny", "Отклонить")}</button>
    </div>
    <div className="hc-instead"><kbd aria-hidden="true">4</kbd><input ref={alternative} value={instead} onChange={e => setInstead(e.target.value)}
      aria-label={t("Tell the model what to do instead", "Что сделать вместо этого")} placeholder={t("Tell the model what to do instead…", "Предложите другое действие…")}
      onKeyDown={e => { if (e.key === "Enter" && !e.nativeEvent.isComposing && !e.shiftKey) { e.preventDefault(); if (!e.repeat) sendAlternative(); } }} />
      <button type="button" title={t("Send alternative", "Отправить свой вариант")} aria-label={t("Send alternative", "Отправить свой вариант")} disabled={!instead.trim() || alternativeTooLong} onClick={sendAlternative}><ArrowUp size={15} /></button>
    </div>
    <small id={hint}>{alternativeTooLong ? t("Shorten the instruction to 20,000 characters.", "Сократите инструкцию до 20 000 символов.") : t("In this card: 1–4 to select · Enter to confirm", "В карточке: 1–4 — выбрать, Enter — подтвердить")}</small>
  </section>;
}
export default PermissionCard;
