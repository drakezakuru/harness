import { createHash } from "node:crypto";
import { chmodSync, copyFileSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { LocalFolderBridge } from "../src/main/bridge";
import { ShellStore } from "../src/main/store";
import { contract, UUID_RE } from "../src/shared/contract";
import type { BridgeEvent, InvokeResult } from "../src/shared/ipc";

type Fields = Record<string, unknown>;
interface HostCase {
  op: string;
  folder?: boolean;
  confirm?: boolean;
  params?: Fields;
  effect?: string;
  cli?: { argv: string[]; stdin: string; exit: number; frames?: Fields[] };
  frames: Fields[];
  exportBytes?: string;
  error?: Fields;
}
const fixtures = resolve(__dirname, "fixtures");
const corpus = JSON.parse(readFileSync(join(fixtures, "bridge-cases.json"), "utf8")) as {
  version: number;
  cases: { id: string; request: unknown; expect: { category: string; code: string } }[];
  host: {
    ownerApiBase: string;
    keyFileName: string;
    credential: string;
    pastedCredential: string;
    corePreview: string;
    configProbe: { request: Fields; argv: string[]; frames: Fields[] };
    modelName: string;
    probe: { path: string; status: number };
    desktopConfig: string;
    workspaceConfigPrefix: string;
    start: { request: Fields; argv: string[]; stdin: Fields; frame: Fields; diagnosticLine: string };
    stop: { stdin: Fields; terminal: Fields };
    cases: HostCase[];
    cliFailure: HostCase;
  };
};

function records(root: string, name: string): Fields[] {
  const file = join(root, name);
  return existsSync(file) ? readFileSync(file, "utf8").trimEnd().split("\n").map((line) => JSON.parse(line) as Fields) : [];
}

function exactPrivateFile(file: string, content: string): void {
  expect(readFileSync(file)).toEqual(Buffer.from(content));
  expect(statSync(file).mode & 0o777).toBe(0o600);
}

describe("bridge corpus parity (Electron host)", () => {
  it("matches every rejection in bridge-cases.json", async () => {
    const root = mkdtempSync(join(tmpdir(), "hd-parity-negative-"));
    const work = join(root, "work");
    mkdirSync(work);
    const bridge = new LocalFolderBridge({
      cli: "/bin/false",
      sessionDir: join(root, "sessions"),
      ownerApiBase: corpus.host.ownerApiBase,
      picker: { selectDirectory: async () => work },
      store: new ShellStore(join(root, "shell.json")),
    });
    try {
      for (const c of corpus.cases) {
        const res = await bridge.rpc(c.request);
        expect(res.ok, c.id).toBe(false);
        if (!res.ok) expect(res.error, c.id).toMatchObject(c.expect);
      }
    } finally {
      await bridge.shutdown();
      rmSync(root, { recursive: true, force: true });
    }
  });

  // Behavioral no-stub gate: a fulfilled RPC or [{type: op}] alone is never enough.
  it("proves every host operation through subprocess receipts or native effects", async () => {
    expect(corpus.version).toBe(2);
    const { host } = corpus;
    const ops = Object.entries(contract.operations).filter(([, spec]) => spec.transport === "host").map(([op]) => op);
    expect(host.cases.map((c) => c.op).sort()).toEqual(ops.sort()); // Also rejects duplicates.

    const temp = mkdtempSync(join(tmpdir(), "hd-parity-positive-"));
    const root = realpathSync(temp);
    const workspace = join(root, 'project café "quoted"');
    const sessions = join(root, "sessions");
    const cli = join(root, "parity-core");
    const key = join(root, host.keyFileName);
    const presetArchive = join(root, "imported-preset.tar.gz");
    const store = join(root, "shell.json");
    mkdirSync(workspace);
    copyFileSync(join(fixtures, "bridge-parity-core.py"), cli);
    chmodSync(cli, 0o700);
    writeFileSync(key, `${["HARNESS", "API", "KEY"].join("_")}=${host.credential}\n`, { mode: 0o600 });
    writeFileSync(presetArchive, "parity-preset-archive", { mode: 0o600 });

    const httpReceipts: Fields[] = [];
    const server = createServer((req, res) => {
      httpReceipts.push({ method: req.method, path: req.url, authorization: req.headers.authorization });
      res.writeHead(host.probe.status, { Connection: "close" }).end(JSON.stringify({ data: [{ id: host.modelName }], description: "provider metadata" }));
    });
    const confirmations: string[] = [];
    let pickerCalls = 0;
    const events: BridgeEvent[] = [];
    const bridge = new LocalFolderBridge({
      cli, sessionDir: sessions, ownerApiBase: host.ownerApiBase, store: new ShellStore(store),
      picker: {
        selectDirectory: async () => workspace,
        selectModelKeyFile: async () => { pickerCalls++; return key; },
        selectPresetArchive: async () => presetArchive,
      },
      confirm: async ({ op }) => { confirmations.push(op); return true; },
      emit: (event) => events.push(event),
    });
    const vars: Fields = {
      WORKSPACE: workspace, SESSIONS: sessions, WORKSPACE_QUOTED: JSON.stringify(workspace),
      SESSIONS_QUOTED: JSON.stringify(sessions), KEY_FILE_QUOTED: JSON.stringify(key),
      KEY_FILE_NAME: host.keyFileName, MODEL_NAME: host.modelName, PASTED_CREDENTIAL: host.pastedCredential,
      CORE_PREVIEW: host.corePreview,
      DESKTOP_CONFIG: join(sessions, "desktop.toml"),
      FOLDER_TOKEN: `sha256:${createHash("sha256").update(workspace).digest("hex").slice(0, 16)}`,
    };
    function expand<T>(value: T): T {
      if (typeof value === "string") {
        const whole = /^@(\w+)@$/.exec(value);
        if (whole) {
          expect(vars, whole[1]).toHaveProperty(whole[1]!);
          return vars[whole[1]!] as T;
        }
        return value.replace(/@(\w+)@/g, (_match, name: string) => {
          expect(typeof vars[name], name).toBe("string");
          return String(vars[name]);
        }) as T;
      }
      if (Array.isArray(value)) return value.map(expand) as T;
      if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, expand(v)])) as T;
      return value;
    }
    async function rpc<T>(request: Fields): Promise<T> {
      const result = await bridge.rpc(request);
      if (!result.ok) throw new Error(`${request.op ?? request.type}: ${JSON.stringify(result.error)}`);
      return result.data as T;
    }
    const confirms = (c: HostCase) => c.confirm || c.op === "model.test" || c.op === "model.save";
    const requestFor = (c: HostCase): Fields => ({
      type: "invoke", op: c.op, params: expand(c.params ?? {}), ...(c.folder ? { folderId: vars.FOLDER_ID } : {}),
    });
    async function confirmed(request: Fields): Promise<Fields> {
      const { confirmed, confirmationId } = await rpc<{ confirmed: boolean; confirmationId: string }>({ ...request, type: "confirm.request" });
      expect(confirmed, String(request.op)).toBe(true);
      expect(confirmationId).toMatch(UUID_RE);
      return { ...request, confirmationId };
    }
    const command = (name: string, expected: Fields) => {
      const rows = records(root, "sidecar.jsonl").filter((row) => row.cmd === name);
      expect(rows, name).toHaveLength(1);
      const { id, ...body } = rows[0]!;
      expect(id).toMatch(UUID_RE);
      expect(body).toEqual(expand(expected));
    };
    let streamId = "";
    function streamEvents() {
      return events.filter((e) => "streamId" in e && e.streamId === streamId);
    }

    try {
      const port = await new Promise<number>((ready, fail) => {
        server.once("error", fail).listen(0, "127.0.0.1", () => {
          const addr = server.address();
          if (!addr || typeof addr === "string") return fail(new Error("loopback listener did not bind"));
          ready(addr.port);
        });
      });
      vars.BASE_URL = `http://127.0.0.1:${port}/v1`;
      vars.BASE_URL_QUOTED = JSON.stringify(vars.BASE_URL);
      const chosen = await rpc<{ id: string; name: string }>({ type: "folder.choose" });
      expect(chosen.name).toBe(basename(workspace));
      expect(chosen.id).toMatch(UUID_RE);
      vars.FOLDER_ID = chosen.id;
      vars.CONFIG = join(sessions, "folders", `${chosen.id}.toml`);
      const chosenArchive = await rpc<{ archiveId: string; fileName: string }>({ type: "preset.chooseArchive" });
      expect(chosenArchive.fileName).toBe("imported-preset.tar.gz");
      expect(chosenArchive.archiveId).toMatch(UUID_RE);
      vars.ARCHIVE_ID = chosenArchive.archiveId;
      vars.PRESET_ARCHIVE = presetArchive;

      for (const c of [...host.cases, host.cliFailure]) {
        const before = records(root, "cli.jsonl").length;
        const prompts = confirmations.length;
        const request = requestFor(c);
        if (c.cli) {
          writeFileSync(join(root, "response.json"), JSON.stringify({
            frames: expand(c.cli.frames ?? c.frames), exit: c.cli.exit, exportBytes: c.exportBytes,
          }));
        }
        const result = await rpc<InvokeResult>(c.confirm ? await confirmed(request) : request);
        expect(result, c.op).toMatchObject({ ok: !c.error, op: c.op, exitCode: c.cli?.exit ?? 0 });
        if (c.error) expect(result.error, c.op).toMatchObject(c.error);
        else expect(result.error, c.op).toBeUndefined();
        expect(confirmations.slice(prompts), c.op).toEqual(confirms(c) ? [c.op] : []);
        const receipts = records(root, "cli.jsonl").slice(before);
        expect(receipts, c.op).toHaveLength(c.cli ? 1 : 0);
        const frame = result.frames[0]!;
        expect(frame, c.op).toBeDefined();

        switch (c.effect) {
          case "staged-key": {
            expect(frame.modelKeyId).toMatch(UUID_RE);
            vars.STAGED_KEY_ID = frame.modelKeyId;
            expect(readdirSync(sessions)).toEqual([]);
            expect(readFileSync(store, "utf8")).not.toContain(host.pastedCredential);
            const probe = host.cases.find((entry) => entry.op === "model.test")!;
            const stagedParams = expand({ ...probe.params, modelKeyId: "@STAGED_KEY_ID@" });
            expect(await rpc<InvokeResult>({ type: "invoke", op: probe.op, params: stagedParams })).toEqual({
              ok: true, op: probe.op, exitCode: 0, text: "", frames: probe.frames,
            });
            expect(confirmations.slice(prompts)).toEqual([probe.op]);
            expect(httpReceipts.splice(0)).toEqual([{ method: "GET", path: host.probe.path, authorization: `Bearer ${host.pastedCredential}` }]);
            expect(readdirSync(sessions)).toEqual([]);
            expect(records(root, "cli.jsonl")).toEqual([]);
            break;
          }
          case "opaque-preview":
            expect(frame.previewToken).toMatch(UUID_RE);
            expect(frame.previewToken).not.toBe(host.corePreview);
            expect(JSON.stringify(result)).not.toContain(host.corePreview);
            vars.PREVIEW_ID = frame.previewToken;
            break;
          case "consume-preview":
            expect(frame.applied).toEqual(["notes.txt"]);
            break;
          case "key-picker":
            expect(pickerCalls).toBe(1);
            expect(frame.modelKeyId).toMatch(UUID_RE);
            vars.MODEL_KEY_ID = frame.modelKeyId;
            break;
          case "model-probe":
            expect(httpReceipts).toEqual([{ method: "GET", path: host.probe.path, authorization: `Bearer ${host.credential}` }]);
            expect(existsSync(join(sessions, "desktop.toml"))).toBe(false);
            break;
          case "private-config": {
            const probe = host.configProbe;
            writeFileSync(join(root, "response.json"), JSON.stringify({ frames: probe.frames, exit: 0 }));
            expect(await rpc<InvokeResult>(probe.request)).toMatchObject({ ok: true, exitCode: 0, frames: probe.frames });
            expect(records(root, "cli.jsonl").slice(before)).toEqual([{ argv: expand(probe.argv), stdin: "", cwd: sessions }]);
            exactPrivateFile(String(vars.DESKTOP_CONFIG), expand(host.desktopConfig));
            break;
          }
          case "persisted-model":
            expect(new ShellStore(store).modelProfile()).toEqual({ baseUrl: vars.BASE_URL, model: host.modelName, keyFile: key });
            expect(readFileSync(store, "utf8")).not.toContain(host.credential);
            break;
          case "start-cycle": {
            expect(frame.grantId).toMatch(UUID_RE);
            vars.GRANT_ID = frame.grantId;
            const now = Date.now();
            expect(frame.expiresAt).toBeGreaterThan(now);
            expect(frame.expiresAt).toBeLessThanOrEqual(now + contract.grants.cycle!.ttlMs);
            vars.GRANT_EXPIRY = frame.expiresAt;
            expect(records(root, "sidecar.jsonl")).toEqual([]);
            ({ streamId } = await rpc<{ streamId: string }>(expand(host.start.request)));
            expect(streamId).toMatch(UUID_RE);
            await expect.poll(() => streamEvents().some((e) => e.kind === "state" && e.state === "running")).toBe(true);
            expect(streamEvents().find((e) => e.kind === "frame")).toMatchObject({ frame: expand(host.start.frame) });
            expect(records(root, "sidecar.jsonl")[0]).toEqual({ argv: expand(host.start.argv), cwd: workspace });
            command("start", host.start.stdin);
            exactPrivateFile(String(vars.CONFIG), expand(host.workspaceConfigPrefix + host.desktopConfig));
            break;
          }
          case "stop-cycle":
            await expect.poll(() => streamEvents().some((e) => e.kind === "state" && e.state === "ended" && e.exitCode === 0)).toBe(true);
            expect(events.find((e) => e.kind === "cycle" && e.envelope.event === "stopped")).toMatchObject({ envelope: host.stop.terminal });
            command("stop", host.stop.stdin);
            break;
          case "consume-preview": {
            const again = await bridge.rpc(await confirmed(request));
            expect(again).toMatchObject({ ok: false, error: { category: "conflict", code: "rollback_preview_required" } });
            expect(records(root, "cli.jsonl").slice(before)).toEqual(receipts);
            break;
          }
          case "private-export": {
            const files = records(root, "cli.jsonl").at(-1)?.argv as string[];
            const dest = files.at(-1)!;
            expect(basename(dest)).toMatch(/^c-host-parity-[0-9a-f]{8}\.md$/);
            vars.EXPORT_FILE = join(sessions, "exports", basename(dest));
            exactPrivateFile(String(vars.EXPORT_FILE), c.exportBytes!);
            break;
          }
          case "private-diagnostics": {
            expect(frame.id).toMatch(/^diag-[0-9a-f-]+$/);
            vars.DIAGNOSTIC_ID = frame.id;
            const path = join(sessions, "diagnostics", `${frame.id}.json`);
            const body = readFileSync(path);
            vars.DIAGNOSTIC_SIZE = body.length;
            expect(statSync(path).mode & 0o777).toBe(0o600);
            expect(JSON.parse(body.toString())).toMatchObject({
              version: 1, id: frame.id, cycles: [{ cycle: host.stop.terminal.cycle, folderId: chosen.id, state: "stopped" }],
              provider_messages: [{ cycle: host.stop.terminal.cycle, lines: [host.start.diagnosticLine] }],
            });
            expect(body.toString()).not.toContain(host.credential);
            break;
          }
          case undefined:
            expect(c.cli, c.op).toBeDefined();
            break;
          default:
            throw new Error(`Unknown corpus effect ${c.effect}`);
        }
        expect(result.frames, c.op).toEqual(expand(c.frames));
        if (c.cli) expect(receipts, c.op).toEqual([{ argv: expand(c.cli.argv), stdin: c.cli.stdin, cwd: sessions }]);
        expect(JSON.stringify(result), c.op).not.toContain(host.credential);
      }
    } finally {
      await bridge.shutdown();
      server.closeAllConnections();
      await new Promise<void>((done) => server.close(() => done()));
      rmSync(root, { recursive: true, force: true });
    }
    // Graceful bridge shutdown reached the same sidecar opened by the grant.
    // The prior assertions establish each operation's effect before cleanup.
  }, 15_000);
});
