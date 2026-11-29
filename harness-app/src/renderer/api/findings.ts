// Reconnaissance clients: findings, raw feed and feed sources — the same read-only catalog rows the panel uses.
import type { DesktopClient } from "./client";
import type { Row } from "./royalApi";

export function findings(client: DesktopClient) {
  return {
    list: (params: Record<string, unknown> = {}) => client.parityData<Row>("findings.list", params),
    ownerActions: (limit?: number) => client.parityData<Row>("findings.owner_actions", limit !== undefined ? { limit } : {}),
    feed: (params: Record<string, unknown> = {}) => client.parityData<Row>("feed.get", params),
    feeds: (params: Record<string, unknown> = {}) => client.parityData<Row>("feeds.list", params),
    feedItems: (params: Record<string, unknown> = {}) => client.parityData<Row>("feeds.items", params),
  };
}

export type Findings = ReturnType<typeof findings>;
