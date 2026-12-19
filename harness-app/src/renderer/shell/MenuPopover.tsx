import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import Icon from "../components/icons";
import { useEscapeLayer } from "./escapeLayers";

export interface MenuEntry<T extends string> {
  id: T;
  label: string;
  description?: string;
  icon?: ReactNode;
  /** Right-side marker of the current choice (a check mark). */
  checked?: boolean;
  /** Tail text rendered after the label in grey (`level`, shortcut). */
  tail?: string;
  risk?: "mid" | "hi";
  disabled?: boolean;
}

interface Props<T extends string> {
  /** Accessible name of the menu. */
  label: string;
  entries: readonly MenuEntry<T>[];
  onPick: (id: T) => void;
  onClose: () => void;
  /** Rendered under the entries (search field, custom limit form, hint). */
  footer?: ReactNode;
  width?: number;
  /** When set, the footer owns the keyboard: arrows stay inside its inputs. */
  footerOwnsKeys?: boolean;
  /** Extra class of the popover card. */
  className?: string;
  autoFocus?: boolean;
}

/**
 * A popover menu of the composer chips (access mode, deadline, model, `/` presets).
 * One tab stop: the card takes focus, ↑/↓ move the active entry, Enter picks, Escape closes.
 * Outside click and focus leaving the card close it.
 */
export default function MenuPopover<T extends string>({ label, entries, onPick, onClose, footer, width, footerOwnsKeys = false, className = "", autoFocus = true }: Props<T>) {
  const uid = useId();
  const card = useRef<HTMLDivElement>(null);
  const buttons = useRef(new Map<T, HTMLButtonElement>());
  const [active, setActive] = useState<T | null>(() => entries.find(e => e.checked && !e.disabled)?.id ?? entries.find(e => !e.disabled)?.id ?? null);
  const activeId = useId();
  useEffect(() => {
    if (!autoFocus || !card.current) return;
    // The chip that opened the menu keeps DOM focus while the menu is open only for pointer users;
    // keyboard users get the first entry selected right away.
    if (document.activeElement?.closest(".sq-popover") !== card.current) card.current.focus({ preventScroll: true });
  }, [autoFocus]);
  useEffect(() => {
    const onPointer = (e: PointerEvent) => {
      if (!card.current?.contains(e.target as Node)) onClose();
    };
    document.addEventListener("pointerdown", onPointer);
    return () => document.removeEventListener("pointerdown", onPointer);
  }, [onClose]);
  useEscapeLayer("composer-popover", true, onClose);
  const enabled = entries.filter(e => !e.disabled);
  function move(delta: 1 | -1) {
    if (!enabled.length) return;
    const at = enabled.findIndex(e => e.id === active);
    const next = enabled[(at + delta + enabled.length) % enabled.length]!.id;
    setActive(next);
    buttons.current.get(next)?.focus();
  }
  function onKey(e: KeyboardEvent<HTMLDivElement>) {
    if (e.nativeEvent.isComposing || e.defaultPrevented) return;
    const inField = (e.target as HTMLElement).closest("input, textarea");
    if (inField) {
      // Escape inside a footer field closes the whole menu.
      if (e.key === "Escape") { e.preventDefault(); onClose(); }
      return;
    }
    switch (e.key) {
      case "ArrowDown": e.preventDefault(); move(1); break;
      case "ArrowUp": e.preventDefault(); move(-1); break;
      case "ArrowRight": case "ArrowLeft": if (!footerOwnsKeys) break; break;
      case "Tab": e.preventDefault(); move(e.shiftKey ? -1 : 1); break;
      case "Home": if (enabled[0]) { e.preventDefault(); setActive(enabled[0].id); buttons.current.get(enabled[0].id)?.focus(); } break;
      case "End": { const last = enabled.at(-1); if (last) { e.preventDefault(); setActive(last.id); buttons.current.get(last.id)?.focus(); } break; }
      case "Enter": case " ": {
        if ((e.target as HTMLElement).closest("button") && !footerOwnsKeys) return; // the focused button handles its own activation
        if (active) { e.preventDefault(); onPick(active); }
        break;
      }
    }
  }
  useLayoutEffect(() => { card.current?.setAttribute("aria-activedescendant", active ? `${activeId}-${active}` : ""); }, [active, activeId]);
  return <div ref={card} className={`sq-popover ${className}`} role="menu" aria-label={label} tabIndex={-1}
    style={width ? { width } : undefined} onKeyDown={onKey} onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) onClose(); }}>
    {entries.map(entry => <button key={entry.id} type="button" role="menuitemradio" aria-checked={entry.checked === true} id={`${activeId}-${entry.id}`}
      ref={el => { if (el) buttons.current.set(entry.id, el); else buttons.current.delete(entry.id); }}
      className="sq-menu-item" data-risk={entry.risk} disabled={entry.disabled}
      onMouseEnter={() => setActive(entry.id)} onClick={() => onPick(entry.id)}>
      {entry.icon}
      <span><b>{entry.label}</b>{entry.tail && <span className="sq-chip-lvl"> {entry.tail}</span>}{entry.description && <small>{entry.description}</small>}</span>
      {entry.checked && <span className="sq-menu-check" aria-hidden="true"><Icon name="check" /></span>}
    </button>)}
    {footer}
  </div>;
}
