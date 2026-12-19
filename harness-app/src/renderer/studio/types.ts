export type ConversationTabKey =
  | "files"
  | "commits"
  | "planner"
  | "terminal"
  | "browser"
  | "usage"
  | "project"
  | "tasklist";
export type TabId = "diff" | "swarm" | "nodes" | "plan" | "cycle-status" | "cycle-plan" | "cycle-diff" | "cycle-rewind" | "review" | `agent:${string}` | `cycle-agent:${string}`
  | `cycle-status:${string}` | `cycle-plan:${string}` | `cycle-diff:${string}` | `cycle-rewind:${string}`;
export type Theme = "system" | "zai-dark" | "dark" | "light" | "zai-light";
export type AgentStatus = "idle" | "running" | "waiting" | "done" | "failed" | "stopped";
export interface StudioSuggestionChip {
  label: string;
  description?: string;
  prompt: string;
  blocking?: false;
}
export interface StudioMessage {
  id: string;
  role: "user" | "assistant" | "tool" | "thought" | "card";
  text: string;
  seconds?: number;
  agent?: string;
  card?: {
    title: string;
    html: string;
    actions?: { label: string; payload: string; requiresHumanGesture?: boolean }[];
    interactive?: boolean;
    requireHumanGesture?: boolean;
  };
  suggestions?: StudioSuggestionChip[];
}
export interface StudioThread {
  id: string; title: string; folderId: string | null; updated: number; running: boolean;
  messages: StudioMessage[];
  agents: { name: string; status: AgentStatus }[];
  completed: number; total: number;
}
export interface DiffEntry {
  path: string;
  /** Source name for a rename or copy in a read-only imported Git patch. */
  previousPath?: string;
  status: string;
  unified_diff?: string;
  /** Native file identities and modes; the UI compares these even for binary diffs. */
  identity?: string;
}
export type DiffOrigin = "none" | "example" | "patch" | "preview" | "staging";
export interface Approval {
  id?: string;
  title: string; detail: string; inspect?: () => void;
  localOnly: true; source: "workspace" | "studio";
}
export interface ResourceDraft { tasksMax: number; memoryMaxMib: number; cpuQuotaPercent: number }
