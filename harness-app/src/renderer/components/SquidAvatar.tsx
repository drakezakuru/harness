// Sqwidix subagent avatar (W046-10/15): our own «squid» — dome, eyes and three tentacles, 8 palette colours.
import type { SubagentColor } from "../../shared/subagents";

export const SQUID_COLORS: Record<SubagentColor, string> = {
  teal: "#2fc6b4", violet: "#9b7bff", orange: "#ff9a4a", blue: "#5aa2ff",
  pink: "#ff6fb1", green: "#4cc777", red: "#ff6b6b", yellow: "#e8c547",
};
const ORDER = Object.keys(SQUID_COLORS) as SubagentColor[];

/** Stable colour for a role without a template colour (hash of the name). */
export function squidColor(color: SubagentColor | null | undefined, name = ""): SubagentColor {
  if (color && color in SQUID_COLORS) return color;
  let h = 0;
  for (const ch of name) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return ORDER[h % ORDER.length]!;
}

export default function SquidAvatar({ color, size = 22, label, mono = false, className }: {
  color?: SubagentColor | null; size?: number; label?: string; mono?: boolean; className?: string;
}) {
  const fill = mono ? "currentColor" : SQUID_COLORS[squidColor(color)];
  return <svg className={`sq-squid${className ? ` ${className}` : ""}`} width={size} height={size} viewBox="0 0 24 24" data-color={mono ? "mono" : squidColor(color)}
    {...(label ? { role: "img", "aria-label": label } : { "aria-hidden": true, focusable: false })}>
    <circle cx="12" cy="12" r="12" fill={fill} opacity=".18" />
    <path d="M6.5 12a5.5 5.5 0 0 1 11 0v2h-11z" fill={fill} />
    <path d="M8 14v3.5M12 14v4.5M16 14v3.5" stroke={fill} strokeWidth="1.8" strokeLinecap="round" />
    {!mono && <><circle cx="10" cy="11" r="1.1" fill="#111" /><circle cx="14" cy="11" r="1.1" fill="#111" /></>}
  </svg>;
}
