// Subagent templates (contract 3 schema, contract 4 IPC): list built-in and user templates, read one,
// save from the editor (validated here and again in main), delete a user template.
import { parseSubagentSaveInput, type SubagentSaveInput, type SubagentTemplate } from "../../shared/subagents";
import type { DesktopClient } from "./client";

export type { SubagentColor, SubagentSaveInput, SubagentTemplate } from "../../shared/subagents";
export { SUBAGENT_COLORS } from "../../shared/subagents";

export function subagents(client: DesktopClient) {
  return {
    async list(): Promise<SubagentTemplate[]> {
      const frame = await client.invokeFrame("subagents.list");
      return Array.isArray(frame.subagents) ? (frame.subagents as SubagentTemplate[]) : [];
    },
    async get(slug: string): Promise<SubagentTemplate> {
      const frame = await client.invokeFrame("subagents.get", { subagentSlug: slug });
      return frame.subagent as SubagentTemplate;
    },
    /** Native confirmation first (a template can grant write tools); null when declined. */
    async save(input: SubagentSaveInput): Promise<SubagentTemplate | null> {
      const subagentJson = JSON.stringify(parseSubagentSaveInput(input));
      const frame = await client.confirmedFrame("subagents.save", { subagentJson });
      return frame ? (frame.subagent as SubagentTemplate) : null;
    },
    async delete(slug: string): Promise<boolean> {
      const frame = await client.confirmedFrame("subagents.delete", { subagentSlug: slug });
      return frame?.deleted === true;
    },
  };
}

export type SubagentsApi = ReturnType<typeof subagents>;
