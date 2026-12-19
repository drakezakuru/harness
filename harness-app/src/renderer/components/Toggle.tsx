// W046-15 toggle: a primary-colour track with a knob (no blue accent).
export default function Toggle({ checked, onChange, label, disabled }: {
  checked: boolean; onChange: (next: boolean) => void; label: string; disabled?: boolean;
}) {
  return <button type="button" role="switch" className="sq-toggle" aria-checked={checked} aria-label={label} disabled={disabled}
    onClick={() => onChange(!checked)}><span aria-hidden="true" /></button>;
}
