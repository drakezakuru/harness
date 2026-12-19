// Settings building blocks from the `subagents`/`editor`/`preset` mock-ups: one row = title + description ⟷ control.
// TODO(merge): тумблер и кнопки могут переехать в renderer/components/* (Z4).
import type { ReactNode } from "react";
import "./sx-tokens.css";
import "./controls.css";

export function Toggle({ checked, onChange, label, disabled }: {
  checked: boolean; onChange: (next: boolean) => void; label: string; disabled?: boolean;
}) {
  return (
    <button type="button" role="switch" aria-checked={checked} aria-label={label} title={label} disabled={disabled}
      className="sx-toggle" data-on={checked || undefined} onClick={() => onChange(!checked)} />
  );
}

export function SettingRow({ title, description, children, leading, id }: {
  title?: ReactNode; description?: ReactNode; children?: ReactNode; leading?: ReactNode; id?: string;
}) {
  return (
    <div className="sx-row" id={id}>
      {leading}
      {(title !== undefined || description !== undefined) && <div className="sx-row-text">
        {title !== undefined && title !== "" && <div className="sx-row-title">{title}</div>}
        {description !== undefined && <div className="sx-row-desc">{description}</div>}
      </div>}
      {children !== undefined && <div className="sx-row-control">{children}</div>}
    </div>
  );
}

export function SettingGroup({ children, label, className }: { children: ReactNode; label?: ReactNode; className?: string }) {
  return <div className={`sx-group${className ? ` ${className}` : ""}`} role={label ? "group" : undefined} aria-label={typeof label === "string" ? label : undefined}>{label ? <h4 className="sx-group-title">{label}</h4> : null}{children}</div>;
}

export function Checkbox({ checked, onChange, label, children, risk, disabled, title }: {
  checked: boolean; onChange: (next: boolean) => void; label: string; children?: ReactNode; risk?: string; disabled?: boolean; title?: string;
}) {
  return (
    <label className="sx-check" title={title} data-disabled={disabled || undefined}>
      <input type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.currentTarget.checked)} aria-label={label} />
      <span className="sx-box" aria-hidden="true" />
      <span>{children ?? label}</span>
      {risk && <i className="sx-risk-dot" role="img" aria-label={risk} title={risk} />}
    </label>
  );
}
