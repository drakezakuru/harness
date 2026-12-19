// Session presets and subagent templates (0.1.4.6, contract 4): main runs the core CLI
// (`sqwidix presets …`, `sqwidix subagents …`) with a fixed argv built here from validated params,
// parses its `--json` output tolerantly (typed frames or one JSON document) and returns only whitelisted DTOs.
// Nothing from the renderer becomes argv text except validated slugs/names; secrets never cross IPC.
import type { OperationName } from "../shared/contract";
import { bridgeError, coreCliError, type BridgeError } from "../shared/errors";
import type { CliFrame, InvokeResult } from "../shared/ipc";
import { parsePresetLayers, parsePresetName, parsePresetSlug, presetFromWire, SESSION_ID_RE } from "../shared/presets";
import { parseSubagentSaveInput, parseSubagentSlug, subagentFromWire, subagentToCoreJson, type SubagentTemplate } from "../shared/subagents";
import { redactText, redactValue } from "./redact";
import { declaredTimeout, runCli } from "./runner";

export const CORE_CATALOG_OPS = [
  "presets.list", "presets.show", "presets.save", "presets.apply", "presets.import", "presets.delete",
  "subagents.list", "subagents.get", "subagents.save", "subagents.delete",
] as const;
export type CoreCatalogOp = (typeof CORE_CATALOG_OPS)[number];

export function isCoreCatalogOp(op: string): op is CoreCatalogOp {
  return (CORE_CATALOG_OPS as readonly string[]).includes(op);
}

export interface CoreCatalogOptions {
  cli: string;
  sessionDir: string;
  /** Private main-generated TOML config (desktop scope without a folder). */
  configFor: (folder?: { id: string; path: string }) => string;
  /** Resolves a main-only native file picker token for `presets.import` (never a raw renderer path). */
  resolvePresetArchive?: (archiveId: string) => string | undefined;
  signal: AbortSignal;
  track?: (run: Promise<unknown>) => () => void;
}

type Built = { argv: string[]; stdin?: string; family: "preset" | "subagent"; saved?: Required<ReturnType<typeof parseSubagentSaveInput>> };

/** Fixed argv per operation. Params were validated by the contract; they are re-parsed here (defence in depth). */
export function buildCoreCatalogCommand(
  op: CoreCatalogOp,
  params: Record<string, unknown>,
  ctx: {
    desktopConfig: () => string;
    folder?: { path: string; config: () => string };
    resolvePresetArchive?: (archiveId: string) => string | undefined;
  },
): Built {
  switch (op) {
    case "presets.list":
      return { family: "preset", argv: ["presets", "list", "--json"] };
    case "presets.show":
      return { family: "preset", argv: ["presets", "show", parsePresetSlug(params["presetSlug"]), "--json"] };
    case "presets.delete":
      return { family: "preset", argv: ["presets", "delete", parsePresetSlug(params["presetSlug"]), "--json"] };
    case "presets.save": {
      const argv = ["presets", "save", parsePresetName(params["presetName"]), "--json", "--config", ctx.desktopConfig()];
      const session = params["sessionId"];
      if (session !== undefined) {
        if (typeof session !== "string" || !SESSION_ID_RE.test(session)) throw bridgeError("invalid_request", "invalid_param", "sessionId: session id expected");
        argv.push("--from", session);
      }
      const turn = params["turn"];
      if (turn !== undefined) {
        if (typeof turn !== "number" || !Number.isSafeInteger(turn) || turn < 0) throw bridgeError("invalid_request", "invalid_param", "turn: integer expected");
        argv.push("--at", String(turn));
      }
      if (params["presetLayers"] !== undefined) argv.push("--layers", parsePresetLayers(params["presetLayers"]).join(","));
      const files = params["presetFiles"];
      if (files !== undefined) {
        if (files !== "manifest" && files !== "snapshot") throw bridgeError("invalid_request", "invalid_param", "presetFiles: manifest|snapshot expected");
        argv.push("--files", files);
      }
      return { family: "preset", argv };
    }
    case "presets.apply": {
      if (!ctx.folder) throw bridgeError("forbidden", "folder_required", "presets.apply: a bound folder is required");
      return {
        family: "preset",
        argv: ["presets", "apply", parsePresetSlug(params["presetSlug"]), "--workdir", ctx.folder.path, "--json", "--config", ctx.folder.config()],
      };
    }
    case "presets.import": {
      const archiveId = params["archiveId"];
      if (typeof archiveId !== "string" || !archiveId) {
        throw bridgeError("invalid_request", "invalid_param", "archiveId: chosen archive token expected");
      }
      const archivePath = ctx.resolvePresetArchive?.(archiveId);
      if (!archivePath) {
        throw bridgeError("invalid_request", "unknown_archive", "presets.import: archive selection expired or unknown; choose the file again");
      }
      return {
        family: "preset",
        argv: ["presets", "import", archivePath, "--json"],
      };
    }
    case "subagents.list":
      return { family: "subagent", argv: ["subagents", "list", "--json"] };
    case "subagents.get":
      return { family: "subagent", argv: ["subagents", "show", parseSubagentSlug(params["subagentSlug"]), "--json"] };
    case "subagents.delete":
      return { family: "subagent", argv: ["subagents", "delete", parseSubagentSlug(params["subagentSlug"]), "--json"] };
    case "subagents.save": {
      const raw = params["subagentJson"];
      if (typeof raw !== "string") throw bridgeError("invalid_request", "invalid_param", "subagentJson: template JSON expected");
      let parsed: unknown;
      try {
        parsed = JSON.parse(raw);
      } catch {
        throw bridgeError("invalid_request", "invalid_param", "subagentJson: invalid template JSON");
      }
      const saved = parseSubagentSaveInput(parsed);
      return { family: "subagent", argv: ["subagents", "save", "--json"], stdin: `${JSON.stringify(subagentToCoreJson(saved))}\n`, saved };
    }
  }
}

const isObj = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** One JSON document from stdout: the last typed frame that is not an error, else the whole stdout or its last JSON line. */
export function coreDocument(frames: readonly CliFrame[], text: string): unknown {
  const typed = [...frames].reverse().find((frame) => frame.type !== "error");
  if (typed) return typed;
  const body = text.trim();
  if (!body) return undefined;
  try {
    return JSON.parse(body);
  } catch {
    const lines = body.split("\n").map((line) => line.trim()).filter(Boolean);
    for (let i = lines.length - 1; i >= 0; i--) {
      try {
        return JSON.parse(lines[i]!);
      } catch {
        // keep looking for the last complete JSON line
      }
    }
    return undefined;
  }
}

export function coreErrorOf(frames: readonly CliFrame[], text: string): { code?: unknown; message?: unknown } | undefined {
  const frame = [...frames].reverse().find((f) => f.type === "error");
  if (frame) return frame;
  const doc = coreDocument([], text);
  if (!isObj(doc)) return undefined;
  if (doc["type"] === "error") return doc;
  if (isObj(doc["error"])) return doc["error"];
  // Core `--json` error documents: `{ok:false, error:<core code>, code:<typed Desktop code>, message}`.
  if (typeof doc["error"] === "string") {
    return { code: doc["code"] ?? doc["error"], message: typeof doc["message"] === "string" ? doc["message"] : doc["error"] };
  }
  return undefined;
}

function rowsOf(doc: unknown, keys: readonly string[]): unknown[] | null {
  if (Array.isArray(doc)) return doc;
  if (!isObj(doc)) return null;
  for (const key of keys) if (Array.isArray(doc[key])) return doc[key];
  return null;
}

function itemOf(doc: unknown, keys: readonly string[]): unknown {
  if (!isObj(doc)) return doc;
  for (const key of keys) if (isObj(doc[key])) return doc[key];
  return doc;
}

export function isFrame(value: CliFrame | BridgeError): value is CliFrame {
  return typeof (value as CliFrame).type === "string";
}

const badOutput = (op: string): BridgeError => bridgeError("protocol", "core_cli_bad_output", `${op}: unexpected core CLI output`);

/** Normalizes a successful core run into exactly one typed frame for the renderer. */
export function normalizeCoreCatalogOutput(
  op: CoreCatalogOp,
  doc: unknown,
  params: Record<string, unknown>,
  saved?: Built["saved"],
  trustWarnings: readonly string[] = [],
): CliFrame | BridgeError {
  switch (op) {
    case "presets.list": {
      const rows = rowsOf(doc, ["presets", "items"]);
      if (!rows) return badOutput(op);
      return { type: op, presets: rows.map(presetFromWire).filter((row) => row !== null) };
    }
    case "presets.show":
    case "presets.save": {
      const preset = presetFromWire(itemOf(doc, ["preset", "manifest"]));
      return preset ? { type: op, preset } : badOutput(op);
    }
    case "presets.import": {
      const row = isObj(doc) ? doc : {};
      const preset = presetFromWire(itemOf(doc, ["preset", "manifest"]));
      if (!preset) return badOutput(op);
      const warnings = Array.isArray(row["warnings"]) ? row["warnings"].filter((w): w is string => typeof w === "string") : [];
      return {
        type: op,
        preset,
        trusted: params["presetImportTrust"] === true && !preset.untrusted,
        warnings: warnings.map((w) => w.slice(0, 500)).slice(0, 20),
      };
    }
    case "presets.apply": {
      const row = isObj(doc) ? doc : {};
      const session = row["session"] ?? row["session_id"] ?? row["sessionId"];
      const warnings = Array.isArray(row["warnings"]) ? row["warnings"].filter((w): w is string => typeof w === "string") : [];
      return {
        type: op,
        slug: String(params["presetSlug"]),
        session: typeof session === "string" && SESSION_ID_RE.test(session) ? session : null,
        // The folder-trust discovery notes come first: what the core found in the folder before trusting it.
        warnings: [...trustWarnings, ...warnings].map((w) => w.slice(0, 500)).slice(0, 20),
      };
    }
    case "presets.delete":
      return { type: op, slug: String(params["presetSlug"]), deleted: true };
    case "subagents.list": {
      const rows = rowsOf(doc, ["subagents", "templates", "roles", "items"]);
      if (!rows) return badOutput(op);
      return { type: op, subagents: rows.map(subagentFromWire).filter((row) => row !== null) };
    }
    case "subagents.get": {
      const subagent = subagentFromWire(itemOf(doc, ["subagent", "template", "role"]));
      return subagent ? { type: op, subagent } : badOutput(op);
    }
    case "subagents.save": {
      const fromCore = subagentFromWire(itemOf(doc, ["subagent", "template", "role"]));
      const fallback: SubagentTemplate | null = saved
        ? { ...saved, builtin: false, overridesBuiltin: false }
        : null;
      const subagent = fromCore && fromCore.slug === saved?.slug ? fromCore : fallback;
      return subagent ? { type: op, subagent } : badOutput(op);
    }
    case "subagents.delete":
      return { type: op, slug: String(params["subagentSlug"]), deleted: true };
  }
}

export class CoreCatalog {
  constructor(private readonly opts: CoreCatalogOptions) {}

  async run(op: CoreCatalogOp, params: Record<string, unknown>, folder?: { id: string; path: string }): Promise<InvokeResult> {
    const built = buildCoreCatalogCommand(op, params, {
      desktopConfig: () => this.opts.configFor(),
      ...(folder ? { folder: { path: folder.path, config: () => this.opts.configFor(folder) } } : {}),
      resolvePresetArchive: this.opts.resolvePresetArchive,
    });
    // 0.1.4.6: the core refuses `presets apply` in a folder it does not trust (`untrusted_workdir`), and the
    // Desktop has no trust operation of its own. The native confirmation was already consumed by the bridge
    // for this request, so that confirmation is the owner's explicit approval to trust THIS folder.
    let trustWarnings: string[] = [];
    if (op === "presets.apply" && folder) {
      trustWarnings = await this.trustFolder(folder.path);
    }
    const raw = await this.exec(op, built.argv, built.stdin);
    const fail = (error: BridgeError): InvokeResult => ({
      ok: false, op, exitCode: raw.code, frames: [], text: "",
      error: { ...error, message: redactText(error.message) },
    });
    if (raw.cancelled) return fail(bridgeError("interrupted", "cancelled_local", "operation was cancelled", raw.code));
    if (raw.timedOut) return fail(bridgeError("unavailable", "core_cli_timeout", `${op}: the core CLI timed out`, raw.code));
    if (raw.code !== 0) return fail(coreCliError(built.family, raw.code, coreErrorOf(raw.frames, raw.text)));
    const frame = normalizeCoreCatalogOutput(op, coreDocument(raw.frames, raw.text), params, built.saved, trustWarnings);
    if (!isFrame(frame)) return fail(frame);
    return { ok: true, op, exitCode: 0, frames: [redactValue(frame)], text: "" };
  }

  /** One fixed core CLI invocation; tracked for cancellation like any other run. */
  private async exec(op: string, argv: string[], stdin?: string) {
    const running = runCli(this.opts.cli, { argv, stdin }, {
      timeoutMs: declaredTimeout(op as OperationName, 15_000),
      cwd: this.opts.sessionDir,
      signal: this.opts.signal,
    });
    const untrack = this.opts.track?.(running);
    try {
      return await running;
    } finally {
      untrack?.();
    }
  }

  /**
   * `sqwidix trust allow <folder> --approve --scope folder --json`: trusts exactly the bound folder, never its
   * parent. Returns the core's discovery notes as warnings; a refusal (a dangerous hook or setting in the
   * folder) stops the apply with the core's reason.
   */
  private async trustFolder(path: string): Promise<string[]> {
    const raw = await this.exec("trust.allow", ["trust", "allow", path, "--approve", "--scope", "folder", "--json"]);
    const doc = coreDocument(raw.frames, raw.text);
    const record = isObj(doc) ? doc : {};
    const discovery = typeof record["discovery"] === "string" ? record["discovery"].trim() : "";
    if (raw.cancelled || raw.timedOut || raw.code !== 0 || record["allowed"] !== true) {
      const reason = typeof record["reason"] === "string" && record["reason"].trim()
        ? record["reason"].trim() : "the core did not trust the folder for the preset";
      throw bridgeError("forbidden", "preset_untrusted", reason.slice(0, 500));
    }
    return discovery ? [discovery.slice(0, 500)] : [];
  }
}
