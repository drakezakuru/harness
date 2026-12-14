export interface FileClaimInfo {
  path: string;
  workerId: string;
  tabId: string;
  expiresAt?: number;
}

/** Claims held by other tabs: the advisory conflicts to warn about for `tabId`. */
export function foreignClaims(claims: readonly FileClaimInfo[] | undefined, tabId: string): FileClaimInfo[] {
  return (claims ?? []).filter(c => c.tabId !== tabId);
}
