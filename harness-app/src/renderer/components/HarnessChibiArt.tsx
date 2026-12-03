// Canvas, graphite, and a little brass. The large ink shapes carry the drawing at 64px.
const ink = "#303635";
const canvas = "#b3bfb6";
const canvasShade = "#788880";
const graphite = "#505d58";
const brass = "#d8b27b";
const skin = "#f2ddc3";
const light = "#f7efdb";

export default function HarnessChibiArt() {
  return (
    <svg className="hc-chibi-art" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 84 84"
      width="76" height="76" aria-hidden="true" focusable="false" pointerEvents="none">
      <g stroke={ink} strokeWidth="2.1" strokeLinecap="round" strokeLinejoin="round">
        {/* Tool roll sticking out behind the left elbow. */}
        <path fill={graphite} d="M15 52.5q4.3-4.2 10.6-1.8l3.8 14.8-9.2 5.2q-3.3 1.3-4.9-2.3l-3.1-10.8q-.6-2.6 2.8-5.1Z" />
        <path fill="none" stroke={canvas} strokeWidth="2.6" d="m14.7 56.7 3.5 10.7" />

        {/* A short, splayed stance and two turned-up boot toes. */}
        <path fill={graphite} d="m29.6 65.7 22.7-.8-.9 9.1-8.8 1.1-3-5.8-3.4 5.7-8.5-2.2Z" />
        <path fill={canvasShade} d="m27.8 71.9 9.1 1.6-.8 5.8q-4.2 1.6-12.4-.7-2.5-.7-.8-3.7 1.2-1.8 4.4-1.4Z" />
        <path fill={canvasShade} d="m42.4 73.6 9.3-1.7 1.7 2.3q4.2-.6 5.2 2.6.7 2.3-2.5 2.9l-11.5.5Z" />

        {/* The raised work glove reads as a wave even without motion. */}
        <path fill={canvasShade} d="m49.5 51.6 9 2.4 5.8-4.9 4.8 5.3-7.5 8.2q-2.1 2.3-5.1.8l-8.9-5.2Z" />
        <path fill={brass} d="m63.2 51.8-1.1-5.6q0-2 1.5-2.1 1.4-.2 2.7 2.8l1.4-5.5q.6-1.8 2.1-1.6 1.6.1 1.5 2.1l-.1 3.5 1.7-2.6q1-1.3 2.3-.6 1.4.8.6 2.9l-2.9 7.1-5.3 3.7Z" />
        <path fill={graphite} d="m62.8 49.8 6.3 4.8-2.5 3.3-6.7-4.9Z" />

        {/* Overalls, broad woven sling, and a stamped H on the keeper. */}
        <path fill={canvas} d="m28 47.3 18.4-2.1q5.1 2.6 6.6 9.1l2.2 12q.5 2.4-2.2 2.9-13.3 2.6-26.2-.7-2.2-.6-1.6-3.5Z" />
        <path fill={graphite} strokeWidth="1.6" d="m46.6 47.8 5.2 3.4-20 18.1-6.3-1.4Z" />
        <g transform="rotate(-9 40 60)">
          <rect x="34.2" y="55.1" width="11.6" height="9.8" rx="2.2" fill={brass} strokeWidth="1.6" />
          <path d="M37.8 57.8v4.4m4.4-4.4v4.4M38 60h4" fill="none" strokeWidth="1.7" />
        </g>
        <path fill={canvasShade} d="M28 49.5q-4.7-1.3-7.1 3.6l-2.7 6.1 6 3.8 5.1-7.5" />
        <path fill={brass} d="M18.4 58q3.4.1 6 3.4.2 4.1-2.9 4.6-2.1.5-4.2-2.2-2.3-2.9 1.1-5.8Z" />

        {/* Soft flight hood with an overhanging fold and a clipped inspection lamp. */}
        <path fill={canvas} d="M16.9 24.4q1.8-6.6 6.4-11.1l-5.2.4q-.7-4.1 6.5-6.7c7.2-2.6 17-2.5 23.4.7 9 4.5 14.8 12.6 15.3 22.2.5 8.6-4.1 17.3-11.4 21.2-6 3.6-15.6 3.5-23.2 1.1l-6.9 1.1q-2.2.3-2.2-2.1l.1-3.4q-7.1-3.3-8.2-9.4c-.9-5.3 1-10.2 5.4-14Z" />
        <path fill={canvasShade} stroke="none" d="M12.4 36.3q1.2 6 8 8.5l5.4 1.8 20.3 1.1q12.8-2.3 16.1-13.1c-1.4 11.6-12 20.2-24.2 18.3l-9.5-1.5-7.9 1 .4-5.2q-7.9-3.3-8.6-10.9Z" />
        <path fill="none" stroke={graphite} strokeWidth="1.5" d="M23.3 13.3q3.2-2.5 8-3.4m4.2-2.6q6.3 3.5 8.1 10.3" />
        <path fill={ink} d="M17.6 34.3c.1-8 6.3-13.3 14.1-14.5 10.9-1.8 22.3 1 25.1 9.4 2.8 8.3-1.6 16.2-9 19.7-7.8 3.8-19.7 1.7-25.7-3.5q-5-4.1-4.5-11.1Z" />
        <path fill={skin} stroke="none" d="M19.8 35.2q.4-6.8 6-9.2l-1.4 4.1q5.9-1.6 9.7-6.2l-1.3 3.7q5.5-.7 9.3-4.9 9.8 1.2 12.5 8.2c2 6.7-2.4 13.6-8.5 16.2-7.6 3-17.4.7-22.3-3.7q-4.2-3.7-4-8.2Z" />
        <path fill="none" strokeWidth="1.45" d="M25.4 32.1q1.8-1.4 4-.9m12.9-1.5q2.1-.9 4.2.1" />
        <g data-chibi-eyes="" style={{ transform: "translate(var(--chibi-eye-x, 0px), var(--chibi-eye-y, 0px))" }} stroke="none">
          <ellipse cx="28" cy="36.6" rx="2.35" ry="3.2" fill={ink} />
          <ellipse cx="44.9" cy="35.4" rx="2.5" ry="3.35" fill={ink} />
          <path fill={light} d="M26.9 35.3a.8.8 0 1 0 1.6 0 .8.8 0 0 0-1.6 0Zm16.9-1.2a.8.8 0 1 0 1.6 0 .8.8 0 0 0-1.6 0Z" />
        </g>
        <path fill="none" strokeWidth="1.65" d="M34.2 41.1q2.4 2.5 5.2-.4" />
        <path fill={graphite} strokeWidth="1.7" d="m52.3 17.2 6.4-2q2.1-.6 3.2 1.3l3.8 7.2q.9 1.9-1.2 2.8L58 28.9q-1.6.6-2.4-1.3L51.2 20q-.9-1.8 1.1-2.8Z" />
        <path fill={brass} strokeWidth="1.4" d="m56.4 17 4.3-1.4q1.5-.4 2.2 1.1l3.4 6.7q.7 1.4-.6 2l-4.4 1.7Z" />
        <path fill="none" stroke={light} strokeWidth="1.7" d="m59.6 18.8 2.6 5.1" />
      </g>
    </svg>
  );
}
