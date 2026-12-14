export interface FileClaimInfo {
  path: string;
  workerId: string;
  tabId: string;
  expiresAt?: number;
}

/** Claims held by other tabs: the advisory conflicts to warn about for `tabId`. */
export function foreignClaims(claims: readonly FileClaimInfo[] | undefined, tabId: string, now = Date.now()): FileClaimInfo[] {
  return (claims ?? []).filter(c => c.tabId !== tabId && (c.expiresAt === undefined || c.expiresAt > now));
}
