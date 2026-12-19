// W046-04 / W046-14 (Z3): presets.* and subagents.* IPC → core CLI, validation, DTO whitelist, typed errors.
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { LocalFolderBridge } from "../src/main/bridge";
import { buildCoreCatalogCommand, coreDocument, isFrame, normalizeCoreCatalogOutput } from "../src/main/core-catalog";
import { ShellStore } from "../src/main/store";
import { contract, ContractError } from "../src/shared/contract";
import { CORE_CLI_ERROR_CODES, coreCliError } from "../src/shared/errors";
import { parseRequest } from "../src/shared/ipc";
import { presetFromWire } from "../src/shared/presets";
import { parseSubagentSaveInput, subagentFromWire } from "../src/shared/subagents";
import { DesktopClient } from "../src/renderer/api/client";
import { presets } from "../src/renderer/api/presets";
import { subagents } from "../src/renderer/api/subagents";

const ctx = { desktopConfig: () => "/s/desktop.toml", folder: { path: "/w/proj", config: () => "/s/folders/f.toml" } };
const invoke = (op: string, params: Record<string, unknown>, extra: Record<string, unknown> = {}) => ({ type: "invoke", op, params, ...extra });
function codeOf(fn: () => unknown): string {
  try {
    fn();
  } catch (err) {
    if (err instanceof ContractError) return err.code;
    throw err;
  }
  return "accepted";
}

describe("presets.* / subagents.* contract", () => {
  it("declares the nine host operations; destructive ones need native confirmation", () => {
    const ops = ["presets.list", "presets.show", "presets.save", "presets.apply", "presets.delete",
      "subagents.list", "subagents.get", "subagents.save", "subagents.delete"];
    for (const op of ops) expect(contract.operations[op]?.transport, op).toBe("host");
    for (const op of ["presets.apply", "presets.delete", "subagents.save", "subagents.delete"]) {
      expect(contract.operations[op]?.confirmation, op).toBe("native");
    }
    expect(contract.operations["presets.apply"]?.folder).toBe("required");
    expect(contract.operations["presets.save"]?.optionalParams).toEqual(["sessionId", "turn", "presetLayers", "presetFiles"]);
  });

  it("validates slugs, names, layers and refuses any key-like field", () => {
    expect(parseRequest(invoke("presets.save", { presetName: "Хранение пресетов", sessionId: "s-1", turn: 3, presetLayers: ["files"], presetFiles: "snapshot" })))
      .toMatchObject({ op: "presets.save" });
    expect(codeOf(() => parseRequest(invoke("presets.save", { presetName: "-rf" })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(invoke("presets.save", { presetName: "a/b" })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(invoke("presets.save", { presetName: "x".repeat(81) })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(invoke("presets.save", { presetName: "ok", presetLayers: ["files", "files"] })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(invoke("presets.save", { presetName: "ok", presetLayers: ["secrets"] })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(invoke("presets.save", { presetName: "ok", presetFiles: "everything" })))).toBe("invalid_param");
    expect(codeOf(() => parseRequest(invoke("presets.save", { presetName: "ok", sessionId: "../x" })))).toBe("invalid_param");
    for (const key of ["apiKey", "api_key", "keyFile", "modelKeyInput", "password", "token"]) {
      expect(codeOf(() => parseRequest(invoke("presets.save", { presetName: "ok", [key]: "v" }))), key).toBe("unexpected_param");
    }
    for (const slug of ["../etc", ".hidden", "-x", "a/b", "", "x".repeat(65)]) {
      expect(codeOf(() => parseRequest(invoke("presets.show", { presetSlug: slug }))), slug).toBe("invalid_param");
    }
    expect(codeOf(() => parseRequest(invoke("subagents.get", { subagentSlug: "Scout" })))).toBe("invalid_param");
  });

  it("validates the subagent editor payload (palette, model, tools, prompt, unknown fields)", () => {
    const ok = { slug: "reviewer", color: "teal", prompt: "Review." };
    expect(parseSubagentSaveInput(ok)).toMatchObject({ slug: "reviewer", title: "reviewer", model: "inherit", readOnly: true, injectAgentsMd: false });
    const bad = (patch: Record<string, unknown>) => codeOf(() => parseRequest(invoke("subagents.save", { subagentJson: JSON.stringify({ ...ok, ...patch }) })));
    expect(bad({ color: "purple" })).toBe("invalid_param");
    expect(bad({ model: "--exec" })).toBe("invalid_param");
    expect(bad({ tools: ["read", "read"] })).toBe("invalid_param");
    expect(bad({ tools: ["rm -rf"] })).toBe("invalid_param");
    expect(bad({ prompt: "" })).toBe("invalid_param");
    expect(bad({ prompt: "x".repeat(32_769) })).toBe("invalid_param");
    expect(bad({ apiKey: "k" })).toBe("invalid_param");
    expect(bad({ injectAgentsMd: "yes" })).toBe("invalid_param");
    expect(codeOf(() => parseRequest(invoke("subagents.save", { subagentJson: "{" })))).toBe("invalid_param");
  });

  it("builds a fixed argv per op; values never become options; save reads stdin JSON", () => {
    expect(buildCoreCatalogCommand("presets.list", {}, ctx).argv).toEqual(["presets", "list", "--json"]);
    expect(buildCoreCatalogCommand("presets.save", { presetName: "Мой пресет", turn: 0 }, ctx).argv)
      .toEqual(["presets", "save", "Мой пресет", "--json", "--config", "/s/desktop.toml", "--at", "0"]);
    expect(buildCoreCatalogCommand("presets.apply", { presetSlug: "p1" }, ctx).argv)
      .toEqual(["presets", "apply", "p1", "--workdir", "/w/proj", "--json", "--config", "/s/folders/f.toml"]);
    expect(() => buildCoreCatalogCommand("presets.apply", { presetSlug: "p1" }, { desktopConfig: ctx.desktopConfig })).toThrow();
    expect(() => buildCoreCatalogCommand("presets.show", { presetSlug: "--all" }, ctx)).toThrow();
    const save = buildCoreCatalogCommand("subagents.save", { subagentJson: JSON.stringify({ slug: "rev", color: "red", prompt: "P", tools: ["read"] }) }, ctx);
    expect(save.argv).toEqual(["subagents", "save", "--json"]);
    expect(JSON.parse(save.stdin!)).toEqual({
      name: "rev", title: "rev", description: "", color: "red", model: "inherit", tools: ["read"],
      disallowed_tools: [], read_only: true, inject_agents_md: false, enabled: true, prompt: "P",
    });
  });
});

describe("core CLI output → whitelisted DTOs and typed errors", () => {
  it("accepts a typed frame, a JSON document, an array or a pretty-printed document", () => {
    const row = { slug: "p1", name: "P1", layers: ["files"] };
    expect(coreDocument([{ type: "presets.list", presets: [row] }], "")).toMatchObject({ presets: [row] });
    expect(coreDocument([], JSON.stringify({ presets: [row] }, null, 2))).toEqual({ presets: [row] });
    expect(coreDocument([], `warming up\n${JSON.stringify([row])}\n`)).toEqual([row]);
    const frame = normalizeCoreCatalogOutput("presets.list", [row], {});
    expect(isFrame(frame) && frame.presets).toEqual([expect.objectContaining({ slug: "p1", layers: { files: { included: true } } })]);
    expect(isFrame(normalizeCoreCatalogOutput("presets.show", "garbage", { presetSlug: "p1" }))).toBe(false);
  });

  it("drops paths, key refs and unknown fields; secrets in text are redacted on the way out", async () => {
    const preset = presetFromWire({
      slug: "p1", name: "P1", [["api", "key"].join("_")]: "dropped-by-whitelist", layers: { settings: { included: true, mode: "full", path: "/home/u/.sqwidix/x", sha256: "nothex" } },
      source: { session_id: "../../etc", turn: -1 }, key_file: "/home/u/key",
    })!;
    expect(preset).toEqual({
      slug: "p1", name: "P1", createdAt: null, source: { sessionId: null, turn: null },
      layers: { settings: { included: true, mode: "full" } }, secretsPolicy: "refs_only", untrusted: false,
    });
    const sub = subagentFromWire({ name: "rev", prompt: "p", source_path: "/home/u/.sqwidix/subagents/rev.md", env: { KEY: "v" }, color: "magenta", model: "--x" })!;
    expect(Object.keys(sub).sort()).toEqual(["builtin", "color", "description", "disallowedTools", "enabled", "injectAgentsMd", "model", "overridesBuiltin", "prompt", "readOnly", "slug", "title", "tools"]);
    expect(sub).toMatchObject({ color: null, model: "inherit" });
  });

  it("maps exit codes and CLI error frames to typed error codes", () => {
    expect(coreCliError("preset", 3)).toMatchObject({ category: "conflict", code: "preset_exists", exitCode: 3 });
    expect(coreCliError("subagent", 4)).toMatchObject({ category: "unavailable", code: "subagent_not_found" });
    expect(coreCliError("preset", 2)).toMatchObject({ category: "usage", code: "core_cli_usage" });
    expect(coreCliError("preset", null)).toMatchObject({ category: "unavailable", code: "core_cli_failed" });
    expect(coreCliError("subagent", 1, { code: "subagent_builtin_readonly", message: "built-in roles are read-only" }))
      .toMatchObject({ category: "partial", code: "subagent_builtin_readonly", message: "built-in roles are read-only" });
    expect(coreCliError("preset", 1, { code: "rm -rf", message: "x" }).code).toBe("core_cli_failed");
    expect(CORE_CLI_ERROR_CODES).toContain("preset_untrusted");
  });
});

describe("presets/subagents through the bridge and a stand-in core CLI", () => {
  const dirs: string[] = [];
  afterEach(() => {
    while (dirs.length) rmSync(dirs.pop()!, { recursive: true, force: true });
  });

  function setup(stdout: string, exit: number, trustOut?: string) {
    const root = mkdtempSync(join(tmpdir(), "hd-catalog-"));
    dirs.push(root);
    const cli = join(root, "core.sh");
    writeFileSync(join(root, "out.txt"), stdout);
    // A stand-in that knows two answers: `trust …` answers with trust-out.txt when the test provides one.
    if (trustOut !== undefined) writeFileSync(join(root, "trust-out.txt"), trustOut);
    writeFileSync(cli, `#!/bin/sh\nd=$(dirname "$0")\nprintf '%s\\n' "$*" >> "$d/argv.txt"\ncat > "$d/stdin.txt"\ncase "$1" in trust) [ ! -f "$d/trust-out.txt" ] || cat "$d/trust-out.txt" ;; *) cat "$d/out.txt" ;; esac\nexit ${exit}\n`);
    chmodSync(cli, 0o700);
    const work = join(root, "work");
    mkdirSync(work);
    const store = new ShellStore(join(root, "shell.json"));
    const folderId = store.addFolder(work, "work").id;
    const bridge = new LocalFolderBridge({
      cli, sessionDir: join(root, "sessions"), ownerApiBase: "https://owner.invalid",
      picker: { selectDirectory: async () => null }, store, confirm: async () => true,
    });
    const client = new DesktopClient({ rpc: (r) => bridge.rpc(r), onEvent: () => () => {} });
    return { root, bridge, client, folderId, argv: () => readFileSync(join(root, "argv.txt"), "utf8").trim().split("\n") };
  }

  it("renderer api lists, saves and deletes through confirmation and gets DTOs back", async () => {
    const row = { name: "rev", title: "Rev", color: "pink", prompt: "Review", read_only: true, builtin: false };
    const ctx = setup(JSON.stringify({ subagents: [row] }), 0);
    const api = subagents(ctx.client);
    expect(await api.list()).toEqual([expect.objectContaining({ slug: "rev", color: "pink", builtin: false })]);
    expect(await api.save({ slug: "rev", color: "pink", prompt: "Review" })).toMatchObject({ slug: "rev", color: "pink" });
    expect(await api.delete("rev")).toBe(true);
    expect(ctx.argv()).toEqual(["subagents list --json", "subagents save --json", "subagents delete rev --json"]);
  });

  it("presets.apply trusts the bound folder (after native confirmation) and runs in it; declined never reaches CLI", async () => {
    const ctx = setup(JSON.stringify({ session: "s-new", warnings: ["2 files differ from the manifest"] }), 0,
      JSON.stringify({ trusted: true, allowed: true, result: "allowed", discovery: "Локальные hooks не найдены." }));
    // Trust discovery notes come first, then the core's own apply warnings.
    expect(await presets(ctx.client).apply("p1", ctx.folderId))
      .toEqual({ slug: "p1", session: "s-new", warnings: ["Локальные hooks не найдены.", "2 files differ from the manifest"] });
    // The owner confirmed the native dialog, so main trusts that single folder before applying the preset.
    expect(ctx.argv()[0]).toMatch(/^trust allow .*\/work --approve --scope folder --json$/);
    expect(ctx.argv()[1]).toMatch(/^presets apply p1 --workdir .*\/work --json --config .*\.toml$/);
    const noFolder = await ctx.bridge.rpc(invoke("presets.apply", { presetSlug: "p1" }));
    expect(noFolder).toMatchObject({ ok: false, error: { code: "folder_required" } });

    // If trust fails (for example a dangerous hook in the folder), apply does not run and the error is typed.
    // `trust allow --approve` answers `allowed: false` with the reason and exit 2 when the folder is not trusted.
    const denied = setup(JSON.stringify({ session: "should-not-run" }), 2, JSON.stringify({ allowed: false, trusted: false, result: "declined", reason: "dangerous hook: pre-commit" }));
    // Without the native confirmation nothing reaches the CLI at all — no trust is ever granted silently.
    const unconfirmed = await denied.bridge.rpc(invoke("presets.apply", { presetSlug: "p1" }, { folderId: denied.folderId }));
    expect(unconfirmed).toMatchObject({ ok: false, error: { code: "confirmation_required" } });
    expect(() => denied.argv()).toThrow();
    await expect(presets(denied.client).apply("p1", denied.folderId)).rejects.toMatchObject({ info: { code: "preset_untrusted" }, message: "dangerous hook: pre-commit" });
    expect(denied.argv()).toHaveLength(1);

    const declined = setup("{}", 0);
    const bridge = new LocalFolderBridge({
      cli: join(declined.root, "core.sh"), sessionDir: join(declined.root, "s2"), ownerApiBase: "https://owner.invalid",
      picker: { selectDirectory: async () => null }, store: new ShellStore(join(declined.root, "shell2.json")), confirm: async () => false,
    });
    const client = new DesktopClient({ rpc: (r) => bridge.rpc(r), onEvent: () => () => {} });
    expect(await presets(client).delete("p1")).toBe(false);
    expect(() => declined.argv()).toThrow();
  });

  it("CLI failures come back as typed, redacted errors", async () => {
    const fakeKey = ["sk", "ant", "api03", "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcd"].join("-");
    const ctx = setup(JSON.stringify({ type: "error", code: "preset_exists", message: `preset p1 exists; key ${fakeKey}` }), 3);
    const res = await ctx.bridge.rpc(invoke("presets.save", { presetName: "p1" }));
    expect(res.ok).toBe(true);
    const data = (res as { data: { ok: boolean; error: { category: string; code: string; message: string } } }).data;
    expect(data.ok).toBe(false);
    expect(data.error).toMatchObject({ category: "conflict", code: "preset_exists" });
    expect(data.error.message).not.toContain(fakeKey);
    expect(data.error.message).toContain("preset p1 exists");

    const missing = setup("not json at all", 4);
    const r2 = await missing.bridge.rpc(invoke("subagents.get", { subagentSlug: "ghost" }));
    expect((r2 as { data: { error: { code: string } } }).data.error.code).toBe("subagent_not_found");

    const garbage = setup("not json at all", 0);
    const r3 = await garbage.bridge.rpc(invoke("presets.list", {}));
    expect((r3 as { data: { error: { code: string } } }).data.error.code).toBe("core_cli_bad_output");
  });
});
