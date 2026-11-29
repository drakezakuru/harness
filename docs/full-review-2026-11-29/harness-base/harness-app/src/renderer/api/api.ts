// Shared backend clients: system/features, servers, copies, models/keys/sources, posts and notifications.
// Same rule as every client here: catalog action ids only, routed through the typed parity bridge.
import type { DesktopClient, ParityOptions } from "./client";
import type { Row } from "./royalApi";

export function api(client: DesktopClient) {
  return {
    system: () => client.parityData<Row>("system.get"),
    features: () => client.parityData<Row>("features.get"),
    setFeatures: (disabled: string[], opts: ParityOptions = {}) =>
      client.parityData<Row>("features.set", { disabled }, { ...opts, confirmed: true }),
    nodes: () => client.parityData<Row>("nodes.list"),
    node: (server_id: string) => client.parityData<Row>("node.get", { server_id }),
    copies: () => client.parityData<Row>("copies.list"),
    deleteCopy: (name: string, opts: ParityOptions = {}) =>
      client.parityData<Row>("copies.delete", { name, confirm_name: name }, { ...opts, confirmed: true }),
    rollbackPoints: (params: Record<string, unknown> = {}) => client.parityData<Row>("rollback.points", params),
    rollbackPreview: (point_id: string, expected_revision: string) => client.parityData<Row>("rollback.preview", { point_id, expected_revision }),
    models: () => client.parityData<Row>("models.get"),
    setModels: (models: string, opts: ParityOptions = {}) =>
      client.parityData<Row>("models.set", { models }, { ...opts, confirmed: true }),
    aliases: () => client.parityData<Row>("aliases.get"),
    credentials: () => client.parityData<Row>("credentials.list"),
    sources: () => client.parityData<Row>("sources.list"),
    tools: () => client.parityData<Row>("tools.list"),
    posts: (params: Record<string, unknown> = {}) => client.parityData<Row>("posts.list", params),
    notifications: () => client.parityData<Row>("notifications.get"),
  };
}

export type Api = ReturnType<typeof api>;
