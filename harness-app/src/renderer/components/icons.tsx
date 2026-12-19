// Sqwidix line icons (W046-15, Q5): our own 16 px set drawn for the 0.1.4.6 mock-ups, stroke 1.6.
// Not Lucide (ISC is outside the MIT/Apache/BSD list) and not ZCode assets.
import type { CSSProperties } from "react";

// p = path, c = circle (cx cy r), r = rect (x y w h rx), f = filled rect (x y w h rx)
const ICONS = {
  plus: ["p M8 3v10M3 8h10"],
  edit: ["p M3 13h3l7-7-3-3-7 7z"],
  clock: ["c 8 8 5.5", "p M8 5v3l2 1.5"],
  puzzle: ["p M3 5h3a2 2 0 1 1 4 0h3v3a2 2 0 1 0 0 4v1H3z"],
  search: ["c 7 7 4", "p M10 10l3 3"],
  filter: ["p M3 4h10M5 8h6M7 12h2"],
  gear: ["c 8 8 2.2", "p M8 2v2M8 12v2M2 8h2M12 8h2M3.8 3.8l1.4 1.4M10.8 10.8l1.4 1.4M3.8 12.2l1.4-1.4M10.8 5.2l1.4-1.4"],
  phone: ["r 5 2 6 12 1.5"],
  folder: ["p M2 4.5h4l1.5 1.5H14v6.5H2z"],
  more: ["c 4 8 .8", "c 8 8 .8", "c 12 8 .8"],
  share: ["p M8 10V3M5 5.5 8 2.5l3 3M3 9v4h10V9"],
  term: ["r 2 3 12 10 2", "p M5 7l2 1.5L5 10M8.5 10.5H11"],
  pane: ["r 2 3 12 10 2", "p M10 3v10"],
  sidebar: ["r 2 3 12 10 2", "p M6 3v10"],
  min: ["p M4 8h8"],
  max: ["r 4 4 8 8 1"],
  expand: ["p M9.5 2.5h4v4M6.5 13.5h-4v-4M13.5 2.5 9 7M2.5 13.5 7 9"],
  x: ["p M4.5 4.5l7 7M11.5 4.5l-7 7"],
  shield: ["p M8 2l5 2v4c0 3-2.2 5-5 6-2.8-1-5-3-5-6V4z"],
  shieldok: ["p M8 2l5 2v4c0 3-2.2 5-5 6-2.8-1-5-3-5-6V4z", "p M6 8l1.5 1.5L10.5 6.5"],
  bulb: ["p M6 12h4M6.5 14h3M8 2a4 4 0 0 0-2.5 7.1V11h5V9.1A4 4 0 0 0 8 2z"],
  chev: ["p M5 6.5l3 3 3-3"],
  right: ["p M6.5 4.5l3.5 3.5-3.5 3.5"],
  left: ["p M9.5 4.5 6 8l3.5 3.5"],
  up: ["p M8 13V3.5M4 7l4-4 4 4"],
  down: ["p M8 3v9.5M4 9l4 4 4-4"],
  stop: ["f 4.5 4.5 7 7 1.5"],
  mic: ["r 6 2 4 7.5 2", "p M4 8a4 4 0 0 0 8 0M8 12v2"],
  brain: ["p M6 3a2 2 0 0 0-2 2 2 2 0 0 0-1 3.5A2 2 0 0 0 5 12a2 2 0 0 0 3 1V3.5A2 2 0 0 0 6 3zM10 3a2 2 0 0 1 2 2 2 2 0 0 1 1 3.5 2 2 0 0 1-2 3.5 2 2 0 0 1-3 1"],
  cmd: ["r 2 3 12 10 2", "p M5 6.5l2 1.5-2 1.5"],
  file: ["p M4 2h5l3 3v9H4z", "p M9 2v3h3"],
  check: ["p M3.5 8.5l3 3 6-7"],
  list: ["p M6 4h7M6 8h7M6 12h7M3 4h.01M3 8h.01M3 12h.01"],
  undo: ["p M5 4 2.5 6.5 5 9", "p M2.5 6.5H10a3.5 3.5 0 0 1 0 7H7"],
  q: ["c 8 8 5.5", "p M6.5 6.5a1.5 1.5 0 1 1 2 1.4c-.4.2-.5.5-.5.9M8 11h.01"],
  net: ["c 8 8 5.5", "p M2.5 8h11M8 2.5c2 2 2 9 0 11M8 2.5c-2 2-2 9 0 11"],
  bookmark: ["p M4.5 2.5h7v11L8 11l-3.5 2.5z"],
  trash: ["p M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.7 9h5.6l.7-9"],
  refresh: ["p M13 8a5 5 0 1 1-1.5-3.5M13 3v3h-3"],
  layers: ["p M8 2.5 14 6 8 9.5 2 6zM2 9.5 8 13l6-3.5"],
  note: ["p M4 2.5h8v11H4z", "p M6 6h4M6 8.5h4M6 11h2"],
  copy: ["r 5 5 8.5 8.5 1.5", "p M3 10.5V3.5a1 1 0 0 1 1-1h7"],
  eye: ["p M1.8 8S4 3.5 8 3.5 14.2 8 14.2 8 12 12.5 8 12.5 1.8 8 1.8 8z", "c 8 8 2"],
  globe: ["c 8 8 5.5", "p M2.5 8h11"],
  book: ["p M8 4.5C6.8 3.4 5 3 2.5 3v9.5C5 12.5 6.8 12.9 8 14c1.2-1.1 3-1.5 5.5-1.5V3C11 3 9.2 3.4 8 4.5zM8 4.5V14"],
  server: ["r 2.5 2.5 11 4.5 1.2", "r 2.5 9 11 4.5 1.2", "p M5 4.75h.01M5 11.25h.01"],
  pulse: ["p M2 8h3l1.5-3.5 3 7L11 8h3"],
  dot: ["c 8 8 3"],
  alert: ["c 8 8 5.5", "p M8 5v3.5M8 11h.01"],
} as const;

export type IconName = keyof typeof ICONS;
export const ICON_NAMES = Object.keys(ICONS) as IconName[];

function shape(spec: string, key: number) {
  const [kind, ...rest] = spec.split(" ");
  if (kind === "p") return <path key={key} d={rest.join(" ")} />;
  const n = rest.map(Number);
  if (kind === "c") return <circle key={key} cx={n[0]} cy={n[1]} r={n[2]} />;
  return <rect key={key} x={n[0]} y={n[1]} width={n[2]} height={n[3]} rx={n[4]} {...(kind === "f" ? { fill: "currentColor" } : {})} />;
}

export default function Icon({ name, size = 16, className, style, label }: {
  name: IconName; size?: number; className?: string; style?: CSSProperties; label?: string;
}) {
  return <svg className={`sq-icon${className ? ` ${className}` : ""}`} width={size} height={size} viewBox="0 0 16 16" fill="none"
    stroke="currentColor" strokeWidth={1.6} strokeLinecap="round" strokeLinejoin="round" style={style} data-icon={name}
    {...(label ? { role: "img", "aria-label": label } : { "aria-hidden": true, focusable: false })}>
    {ICONS[name].map(shape)}
  </svg>;
}
