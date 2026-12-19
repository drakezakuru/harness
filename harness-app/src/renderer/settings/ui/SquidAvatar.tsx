// TODO(merge): заменить на renderer/components/* (аватар-кальмарик Z4).
// Sqwidix subagent avatar from the approved mock-ups: dome, eyes and three tentacles in the template colour.
export const SQUID_COLORS = {
  teal: "#2fc6b4", violet: "#9b7bff", orange: "#ff9a4a", blue: "#5aa2ff",
  pink: "#ff6fb1", green: "#4cc777", red: "#ff6b6b", yellow: "#e8c547",
} as const;
export type SquidColor = keyof typeof SQUID_COLORS;

export function squidColor(color: string | null | undefined): string {
  return color && color in SQUID_COLORS ? SQUID_COLORS[color as SquidColor] : "var(--sx-fg-2)";
}

export function SquidAvatar({ color, size = 22, className }: { color: string | null | undefined; size?: number; className?: string }) {
  const c = squidColor(color);
  return (
    <svg className={className ?? "sx-squid"} width={size} height={size} viewBox="0 0 24 24" aria-hidden="true" focusable="false"
      data-color={color ?? undefined}>
      <circle cx="12" cy="12" r="12" fill={c} opacity=".18" />
      <path d="M6.5 12a5.5 5.5 0 0 1 11 0v2h-11z" fill={c} />
      <path d="M8 14v3.5M12 14v4.5M16 14v3.5" stroke={c} strokeWidth="1.8" strokeLinecap="round" />
      <circle cx="10" cy="11" r="1.1" fill="#111" />
      <circle cx="14" cy="11" r="1.1" fill="#111" />
    </svg>
  );
}
