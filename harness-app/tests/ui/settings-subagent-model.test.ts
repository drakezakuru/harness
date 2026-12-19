// W046-14 (settings): the subagent template model — tool normalisation and risk, slug derivation, badges.
import { describe, expect, it } from "vitest";
import {
  categoryRisk, demoSubagents, fallbackRisk, nativeSubagents, NEVER_GRANTABLE_TOOLS, slugFor, toolsBadge, toolsOf,
  TOOL_CATEGORIES,
} from "../../src/renderer/settings/subagentModel";
import type { SubagentTemplate } from "../../src/shared/subagents";

const row = (patch: Partial<SubagentTemplate>): SubagentTemplate => ({
  slug: "x", title: "X", description: "", color: "teal", model: "inherit", tools: [], disallowedTools: [], readOnly: true,
  injectAgentsMd: false, prompt: "p", builtin: false, overridesBuiltin: false, enabled: true, ...patch,
});

describe("subagent template model (W046-14)", () => {
  it("reads tools from plain names and from {name, risk} rows, keeping the core's risk", () => {
    expect([...toolsOf(row({ tools: ["read", "write"] })).keys()]).toEqual(["read", "write"]);
    const withRisk = toolsOf(row({ tools: [{ name: "web_search", risk: "network" }, { name: "read", risk: null }] as unknown as string[] }));
    expect(withRisk.get("web_search")).toBe("network");
    expect(withRisk.get("read")).toBeNull();
    expect(toolsOf(row({ tools: "not-a-list" as unknown as string[] })).size).toBe(0);
    expect(toolsOf(row({ tools: [{ nope: 1 }, null, "grep"] as unknown as string[] })).size).toBe(1);
  });

  it("marks writing and network tool groups with the red-dot risk", () => {
    const by = (id: string) => TOOL_CATEGORIES.find((c) => c.id === id)!;
    expect(categoryRisk(by("read"))).toBeNull();
    expect(categoryRisk(by("write"))).toBe("write");
    expect(categoryRisk(by("commands"))).toBe("write");
    expect(categoryRisk(by("network"))).toBe("network");
    // `browser_click`/`browser_type` are in both core sets; the core reports `write` first (`tool_risk`).
    expect(categoryRisk(by("browser"))).toBe("write");
    expect(categoryRisk(by("browser"), new Map([["browser_click", null], ["browser_type", null]]))).toBe("network");
    expect(categoryRisk(by("mcp"))).toBe("write");
    // The core's per-tool risk wins over the fallback table — including an explicit `null` ("no risk").
    expect(categoryRisk(by("write"), new Map([["write", null], ["edit", null], ["str_replace", null]]))).toBeNull();
    expect(categoryRisk(by("write"), new Map([["edit", null]]))).toBe("write"); // `write` itself is still a fallback
    expect(categoryRisk(by("commands"), new Map([["run_background", "network"], ["stop_background", "network"]]))).toBe("network");
    expect(fallbackRisk("browser_click")).toBe("write");
  });

  it("never offers tools the core would drop from a user template", () => {
    // A user template is saved with can_spawn=false; the core removes spawn/wait_children from its tools.
    const known = TOOL_CATEGORIES.flatMap((c) => [...c.tools]);
    for (const tool of NEVER_GRANTABLE_TOOLS) expect(known).not.toContain(tool);
    expect(NEVER_GRANTABLE_TOOLS).toEqual(["spawn", "wait_children"]);
    // Every category is a group of real tool names and they do not overlap.
    const all = TOOL_CATEGORIES.flatMap((c) => [...c.tools]);
    expect(new Set(all).size).toBe(all.length);
  });

  it("derives a lowercase slug from a name, transliterating Cyrillic and avoiding collisions", () => {
    expect(slugFor("Разведчик")).toBe("razvedchik");
    expect(slugFor("  Security Review!  ")).toBe("security-review");
    expect(slugFor("Безопасность")).toBe("bezopasnost");
    expect(slugFor("Тестировщик", new Set(["testirovschik"]))).toBe("testirovschik-2");
    expect(slugFor("!!!")).toBe("subagent");
    expect(slugFor("a".repeat(80))).toHaveLength(40);
    for (const name of ["Разведчик", "security", "!!!", "a".repeat(80), "1 задача"]) {
      expect(slugFor(name)).toMatch(/^[a-z0-9][a-z0-9-]{0,47}$/);
    }
  });

  it("builds the tool badge: all tools, read only · N, and Russian plural forms", () => {
    expect(toolsBadge(row({ tools: [] }), "ru")).toBe("все инструменты");
    expect(toolsBadge(row({ tools: ["read", "grep", "search_text", "search_files"], readOnly: true }), "ru")).toBe("только чтение · 4");
    expect(toolsBadge(row({ tools: ["read", "grep", "search_text", "code_search", "search_files"], readOnly: false }), "ru")).toBe("5 инструментов");
    expect(toolsBadge(row({ tools: ["read", "grep", "search_text"], readOnly: false }), "en")).toBe("3 tools");
    expect(toolsBadge(row({ tools: ["read", "grep"], readOnly: false }), "ru")).toBe("2 инструмента");
    expect(toolsBadge(row({ tools: ["read"], readOnly: false }), "ru")).toBe("1 инструмент");
    expect(toolsBadge(row({ tools: ["read"], readOnly: false }), "en")).toBe("1 tool");
    const n = (count: number) => row({ tools: Array.from({ length: count }, (_, i) => `t${i}`), readOnly: false });
    expect(toolsBadge(n(11), "ru")).toBe("11 инструментов");
    expect(toolsBadge(n(21), "ru")).toBe("21 инструмент");
    expect(toolsBadge(n(22), "en")).toBe("22 tools");
  });

  it("demo source (web preview) reproduces the approved mock-up list and applies edits in memory", async () => {
    const source = demoSubagents();
    const list = await source.list();
    expect(list.map((r) => [r.title, r.builtin, r.enabled])).toEqual([
      ["Разведчик", false, true], ["Безопасность", false, true], ["Тестировщик", false, false], ["general", true, true],
    ]);
    expect(toolsBadge(list[0]!, "ru")).toBe("только чтение · 4");
    expect(toolsBadge(list[1]!, "ru")).toBe("5 инструментов");
    expect(toolsBadge(list[3]!, "ru")).toBe("все инструменты");
    const saved = await source.save({ slug: "tester", title: "Тестировщик", description: "", color: "orange", model: "inherit",
      tools: ["read"], readOnly: true, injectAgentsMd: false, prompt: "p", enabled: true });
    expect(saved?.enabled).toBe(true);
    expect((await source.list()).find((r) => r.slug === "tester")!.enabled).toBe(true);
    expect(await source.remove("general")).toBe(false); // built-in roles cannot be deleted
    expect(await source.remove("tester")).toBe(true);
    await expect(source.get("nope")).rejects.toThrow();
  });

  it("native source talks only to the bridge API with the contract's operation names and parameters", async () => {
    const template = row({ slug: "a", title: "A", tools: ["read"], prompt: "p" });
    const calls: { op: string; params: unknown }[] = [];
    const client = {
      async invokeFrame(op: string, params?: unknown) {
        calls.push({ op, params });
        if (op === "subagents.list") return { subagents: [template] };
        if (op === "subagents.get") return { subagent: template };
        throw new Error(`unexpected ${op}`);
      },
      async confirmedFrame(op: string, params?: unknown) {
        calls.push({ op, params });
        if (op === "subagents.save") return { subagent: template };
        if (op === "subagents.delete") return { deleted: true };
        throw new Error(`unexpected ${op}`);
      },
    };
    const source = nativeSubagents(client as never);
    expect(await source.list()).toEqual([template]);
    expect(await source.get("a")).toEqual(template);
    const saved = await source.save({ slug: "a", title: "A", description: "", color: "teal", model: "inherit", tools: ["read"],
      readOnly: true, injectAgentsMd: false, prompt: "p", enabled: false });
    expect(saved).toEqual(template);
    expect(await source.remove("a")).toBe(true);
    // The save payload travels as one JSON string of the contract-3 template (`subagentJson`), `enabled` included.
    expect(calls.map((c) => c.op)).toEqual(["subagents.list", "subagents.get", "subagents.save", "subagents.delete"]);
    const save = calls[2]!.params as { subagentJson: string };
    expect(JSON.parse(save.subagentJson)).toMatchObject({ slug: "a", color: "teal", enabled: false, tools: ["read"] });
    expect(calls[3]!.params).toEqual({ subagentSlug: "a" });
  });

  it("a declined native confirmation (null) is reported as not saved / not deleted", async () => {
    const source = nativeSubagents({ confirmedFrame: async () => null } as never);
    expect(await source.save({ slug: "a", color: "teal", prompt: "p" })).toBeNull();
    expect(await source.remove("a")).toBe(false);
  });
});
