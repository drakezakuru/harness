/** H08-S04-09: strictly allow-scripts only; NEVER allow-same-origin. */
export const CARD_IFRAME_SANDBOX = "allow-scripts" as const;

export function verifyHumanGesture(event: { isTrusted?: boolean } | null | undefined): boolean {
  return Boolean(event && event.isTrusted === true);
}
