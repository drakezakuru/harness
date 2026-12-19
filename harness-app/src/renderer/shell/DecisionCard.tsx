import { useEffect, useId, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import Icon from "../components/icons";
import { useI18n } from "../i18n";

export interface DecisionOption<T extends string> {
  id: T;
  label: string;
  description?: string;
}

interface Props<T extends string> {
  /** Grey chip before the title (`Файлы`, `Разрешение`); status tint with `tone`. */
  tag: string;
  tone?: "ok";
  title: string;
  /** Mono detail at the right of the header (`+48 −0`). */
  stat?: string;
  /** `‹1/2›` paging over several pending items. */
  pager?: { index: number; total: number; onPrev: () => void; onNext: () => void };
  options: readonly DecisionOption<T>[];
  /** Option highlighted when the card appears (the engine default or the safest choice). */
  initial?: T | null;
  onPick: (id: T) => void | Promise<unknown>;
  /** Free-text answer row (own answer, revision note, «what to do instead»). */
  free?: { placeholder: string; submit: (text: string) => void | Promise<unknown> };
  /** Content shown between the header and the options (the plan preview). */
  preview?: ReactNode;
  hint: ReactNode;
  /** Footer: secondary (outline, also bound to Esc) and primary (inverse; another label when the free row is highlighted). */
  secondary?: { label: string; run: () => void };
  primary: { label: string; freeLabel?: string };
  busy?: boolean;
  label: string;
}

/**
 * Decision card that takes the place of the composer (W046-09, mock-ups `ask` / `approve`):
 * tag + bold title + `‹1/2›`, numbered options with explanations, an optional free-text row, and the
 * footer with a hint, «Пропустить / Запретить» and «Продолжить / Разрешить».
 *
 * Choosing and confirming are two steps: 1–9, Tab, ↑/↓ or a click highlight an option; Enter or the
 * primary button confirm it (a click on the already highlighted option confirms too). Esc runs the
 * secondary action. The card itself takes focus first, so a stray Enter that dismissed the previous
 * card authorizes nothing.
 */
export default function DecisionCard<T extends string>({ tag, tone, title, stat, pager, options, initial, onPick, free, preview, hint, secondary, primary, busy = false, label }: Props<T>) {
  const { t } = useI18n();
  const headingId = useId(), hintId = useId();
  const freeIndex = free ? options.length : -1;
  const count = options.length + (free ? 1 : 0);
  const [selected, setSelected] = useState<number>(() => {
    const at = initial ? options.findIndex((o) => o.id === initial) : -1;
    return at >= 0 ? at : freeIndex === 0 ? 0 : -1;
  });
  const [text, setText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const group = useRef<HTMLElement>(null);
  const optionButtons = useRef(new Map<number, HTMLButtonElement>());
  const freeInput = useRef<HTMLInputElement>(null);

  useEffect(() => { group.current?.focus({ preventScroll: true }); }, []);
  useEffect(() => {
    // Only the incoming request decides the first highlight.
    const at = initial ? options.findIndex((o) => o.id === initial) : -1;
    setSelected(at >= 0 ? at : freeIndex === 0 ? 0 : -1);
    setText(""); setError(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initial, title]);

  const isFree = (i: number) => i === freeIndex;
  const tooLong = text.length > 20_000;
  const canConfirm = !busy && selected >= 0 && (isFree(selected) ? text.trim().length > 0 && !tooLong : true);

  async function confirm(i: number) {
    if (busy || i < 0) return;
    if (isFree(i)) {
      const value = text.trim();
      if (!value || tooLong) return;
      try { await free!.submit(value); setText(""); } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
      return;
    }
    await onPick(options[i]!.id);
  }

  function highlight(i: number, focus = true) {
    setSelected(i);
    if (!focus) return;
    if (isFree(i)) freeInput.current?.focus();
    else optionButtons.current.get(i)?.focus();
  }

  function shortcuts(e: KeyboardEvent<HTMLElement>) {
    if (e.defaultPrevented || e.ctrlKey || e.altKey || e.metaKey || e.nativeEvent.isComposing) return;
    const digit = /^[1-9]$/.exec(e.key);
    if (digit && !e.shiftKey) {
      const at = Number(digit[0]) - 1;
      if (at < count) { e.preventDefault(); highlight(at); }
      return;
    }
    if ((e.key === "Tab" || e.key === "ArrowDown" || e.key === "ArrowUp") && count > 1) {
      // Inside the free-text row Tab keeps its normal meaning (leave the card).
      if (isFree(selected) && e.key === "Tab") return;
      e.preventDefault();
      const back = e.key === "ArrowUp" || (e.key === "Tab" && e.shiftKey);
      highlight(((selected < 0 ? (back ? 1 : -1) : selected) + (back ? -1 : 1) + count) % count);
      return;
    }
    if (e.key === "Escape" && secondary) { e.preventDefault(); e.stopPropagation(); secondary.run(); return; }
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!e.repeat) void confirm(selected);
    }
  }

  return <section ref={group} className="hc-decide" role="region" aria-label={label} aria-describedby={hintId} tabIndex={0} onKeyDown={shortcuts}>
    <div className="hc-decide-q">
      {tag && <span className="sq-tag" data-tone={tone}>{tag}</span>}
      <b id={headingId}>{title}</b>
      {stat && <span className="hc-decide-stat">{stat}</span>}
      {pager && <span className="hc-decide-pg">
        <button type="button" className="sq-icon-btn" aria-label={t("Previous question", "Предыдущий вопрос")} disabled={pager.index <= 0} onClick={pager.onPrev}><Icon name="left" size={14} /></button>
        <span aria-live="polite">{pager.index + 1}/{pager.total}</span>
        <button type="button" className="sq-icon-btn" aria-label={t("Next question", "Следующий вопрос")} disabled={pager.index + 1 >= pager.total} onClick={pager.onNext}><Icon name="right" size={14} /></button>
      </span>}
    </div>
    {preview}

    <div className="hc-decide-opts" role="radiogroup" aria-labelledby={headingId}>
      {options.map((opt, i) => {
        const picked = selected === i;
        return <button key={opt.id} type="button" role="radio" aria-checked={picked} aria-label={`${i + 1}. ${opt.label}`}
          ref={(el) => { if (el) optionButtons.current.set(i, el); else optionButtons.current.delete(i); }}
          className={`hc-opt${picked ? " pick" : ""}`} data-option-id={opt.id} disabled={busy}
          onMouseEnter={() => setSelected(i)} onFocus={() => setSelected(i)}
          onClick={() => { if (picked) void confirm(i); else highlight(i, false); }}>
          <span className="hc-opt-k" aria-hidden="true">{i + 1}</span>
          <span><b>{opt.label}</b>{opt.description && <small>{opt.description}</small>}</span>
        </button>;
      })}
      {free && <div className={`hc-opt hc-opt-free${selected === freeIndex ? " pick" : ""}`} role="radio" aria-checked={selected === freeIndex} aria-label={`${options.length + 1}. ${free.placeholder}`}
        data-testid="decide-free-row" onMouseEnter={() => setSelected(freeIndex)} onClick={() => highlight(freeIndex)}>
        <span className="hc-opt-k" aria-hidden="true">{options.length + 1}</span>
        <input ref={freeInput} aria-label={free.placeholder} placeholder={free.placeholder} value={text} disabled={busy}
          onFocus={() => setSelected(freeIndex)}
          onChange={(e) => { setText(e.target.value); setSelected(freeIndex); }}
          onKeyDown={(e) => {
            if (e.key === "Escape" && secondary) { e.preventDefault(); e.stopPropagation(); secondary.run(); return; }
            if (e.key === "Enter" && !e.nativeEvent.isComposing) { e.preventDefault(); if (!e.repeat) void confirm(freeIndex); }
          }} />
      </div>}
    </div>
    {(tooLong || error) && <p className="hc-validation" role="status">{tooLong ? t("Shorten the answer to 20,000 characters.", "Сократите ответ до 20 000 символов.") : error}</p>}

    <div className="hc-decide-foot">
      <span id={hintId} className="hc-decide-hint">{hint}</span>
      <span className="hc-decide-actions">
        {secondary && <button type="button" className="sq-btn sq-btn-s" disabled={busy} onClick={secondary.run}>{secondary.label}</button>}
        <button type="button" className="sq-btn sq-btn-p" disabled={!canConfirm} onClick={() => void confirm(selected)}>
          {isFree(selected) && primary.freeLabel ? primary.freeLabel : primary.label}
        </button>
      </span>
    </div>
  </section>;
}
