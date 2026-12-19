// TODO(merge): заменить на renderer/components/* (набор иконок Z4).
// Own line icons from the approved 0.1.4.6 mock-ups (16px grid, stroke 1.6). No third-party icon set (Q5).
import type { SVGProps } from "react";

const PATHS = {
  plus: <path d="M8 3v10M3 8h10" />,
  edit: <path d="M3 13h3l7-7-3-3-7 7z" />,
  clock: <><circle cx="8" cy="8" r="5.5" /><path d="M8 5v3l2 1.5" /></>,
  puzzle: <path d="M3 5h3a2 2 0 1 1 4 0h3v3a2 2 0 1 0 0 4v1H3z" />,
  search: <><circle cx="7" cy="7" r="4" /><path d="M10 10l3 3" /></>,
  gear: <><circle cx="8" cy="8" r="2.2" /><path d="M8 2v2M8 12v2M2 8h2M12 8h2M3.8 3.8l1.4 1.4M10.8 10.8l1.4 1.4M3.8 12.2l1.4-1.4M10.8 5.2l1.4-1.4" /></>,
  folder: <path d="M2 4.5h4l1.5 1.5H14v6.5H2z" />,
  term: <><rect x="2" y="3" width="12" height="10" rx="2" /><path d="M5 7l2 1.5L5 10M8.5 10.5H11" /></>,
  shield: <path d="M8 2l5 2v4c0 3-2.2 5-5 6-2.8-1-5-3-5-6V4z" />,
  brain: <path d="M6 3a2 2 0 0 0-2 2 2 2 0 0 0-1 3.5A2 2 0 0 0 5 12a2 2 0 0 0 3 1V3.5A2 2 0 0 0 6 3zM10 3a2 2 0 0 1 2 2 2 2 0 0 1 1 3.5 2 2 0 0 1-2 3.5 2 2 0 0 1-3 1" />,
  cmd: <><rect x="2" y="3" width="12" height="10" rx="2" /><path d="M5 6.5l2 1.5-2 1.5" /></>,
  chev: <path d="M5 6.5l3 3 3-3" />,
  right: <path d="M6.5 4.5l3.5 3.5-3.5 3.5" />,
  left: <path d="M9.5 4.5 6 8l3.5 3.5" />,
  bookmark: <path d="M4.5 2.5h7v11L8 11l-3.5 2.5z" />,
  trash: <path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.7 9h5.6l.7-9" />,
  refresh: <path d="M13 8a5 5 0 1 1-1.5-3.5M13 3v3h-3" />,
  layers: <path d="M8 2.5 14 6 8 9.5 2 6zM2 9.5 8 13l6-3.5" />,
  net: <><circle cx="8" cy="8" r="5.5" /><path d="M2.5 8h11M8 2.5c1.8 2 1.8 9 0 11M8 2.5c-1.8 2-1.8 9 0 11" /></>,
  share: <path d="M8 10V3M5 5.5 8 2.5l3 3M3 9v4h10V9" />,
  down: <path d="M8 3v9.5M4 9l4 4 4-4" />,
  pulse: <path d="M2 8h3l1.5-3.5 3 7L11 8h3" />,
  x: <path d="M4.5 4.5l7 7M11.5 4.5l-7 7" />,
  // Not in the mock-up symbol table: own line icon in the same grid/stroke (replaces the former `lucide-react` BookOpen).
  server: <><rect x="2.5" y="2.5" width="11" height="4.5" rx="1.2" /><rect x="2.5" y="9" width="11" height="4.5" rx="1.2" /><path d="M5 4.75h.01M5 11.25h.01" /></>,
  book: <path d="M8 4.5C6.8 3.4 5 3 2.5 3v9.5C5 12.5 6.8 12.9 8 14c1.2-1.1 3-1.5 5.5-1.5V3C11 3 9.2 3.4 8 4.5zM8 4.5V14" />,
} as const;

export type IconName = keyof typeof PATHS;

export function Icon({ name, size = 16, ...rest }: { name: IconName; size?: number } & SVGProps<SVGSVGElement>) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth={1.6}
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false" {...rest}>
      {PATHS[name]}
    </svg>
  );
}
