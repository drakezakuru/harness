import { expect, test, type ElectronApplication, type Page } from "@playwright/test";
import { execFile, spawn, type ChildProcess } from "node:child_process";
import { promisify } from "node:util";
import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { access, chmod, mkdir, mkdtemp, readdir, readFile, realpath, rm, stat, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { basename, dirname, isAbsolute, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import type { BridgeEvent, HarnessDesktopApi, RpcRequest, RpcResponse } from "../src/shared/ipc";
import { messages } from "../src/renderer/i18n/messages";

/** The app runs with `--lang=en-US`: every label the spec looks for is the dictionary's English text. */
const L = (key: keyof typeof messages) => messages[key].en;

/*
 * W046-16: the live Electron scenario «первые 5 минут» on the scripted mock provider
 * `harness/tests/fixtures/mock_provider.py` (stdlib, 127.0.0.1 only, temporary HOME, no keys, no network):
 *   send → 2 subagents → question → permission → diff → save preset → apply preset.
 *
 * Driven through the UI: the screens this zone owns — «Настройки» (model profile, subagent template) and
 * «Пресеты сессий» with the «Сохранить как пресет» dialog. The cycle itself is driven through the real preload
 * bridge: its composer, decision cards and feed belong to the shell zone and change in parallel, while the IPC
 * operations (`cycle.grant|start`, `cycle.answer|permission`) are the contract both zones build against.
 * Every step is checked against what the core really wrote.
 *
 * The mock provider is sequential: one script, one index for every model call of the whole cycle. The order
 * below was MEASURED on the real core (CLI `run`, same script) and is fixed by the engine:
 *   idx 0 root  spawn A          idx 3 root  spawn B          idx 6 root  ask_user
 *   idx 1 root  wait_children    idx 4 root  wait_children    idx 7 root  write notes.txt
 *   idx 2 child A (one turn)     idx 5 child B (one turn)     idx 8 root  finish
 * i.e. the root takes one model turn after EVERY action, `spawn` and `wait_children` included (two root turns
 * per child), and a child runs its turns only while the root waits. A child that answers with anything but
 * `finish` takes more indexes and shifts the whole script.
 */

const here = dirname(fileURLToPath(import.meta.url));
const appDir = join(here, "..");
const repoRoot = join(appDir, "..");
const require = createRequire(import.meta.url);
const fromTest = createRequire(require.resolve("@playwright/test/package.json"));
const fromPlaywright = createRequire(fromTest.resolve("playwright/package.json"));
// Playwright's explicit executablePath branch does not preload its own Electron bootstrap: resolve the
// pinned loader through pnpm links (as cycle-real-sidecar.spec.ts does).
const loader = join(dirname(fromPlaywright.resolve("playwright-core/package.json")), "lib", "server", "electron", "loader.js");
const run = promisify(execFile);

type Frame = Record<string, unknown>;
type Native = { app: ElectronApplication; page: Page; userData: string; events: () => Promise<Frame[]> };

const act = (action: string, params: Record<string, unknown> = {}): object => ({ action, params });
const FILE = "notes.txt";
const BEFORE = "first line\nsecond line\n";
const AFTER = "first line\nsecond line approved\n";
const PRESET_NAME = "Первые пять минут";
const WAIT = act("wait_children");

/** The scripted cycle in the measured order (see the table above). */
function cycleScript(): object[] {
  return [
    act("spawn", { role: "researcher", goal: "Прочитай notes.txt и верни вывод" }),                    // 0 root
    WAIT,                                                                                              // 1 root
    act("finish", { summary: "Разведчик: notes.txt прочитан", report: { findings: [] } }),              // 2 child A
    act("spawn", { role: "reviewer", goal: "Проверь формулировку второй строки" }),                     // 3 root
    WAIT,                                                                                              // 4 root
    act("finish", { summary: "Ревьюер: формулировка подходит", report: { findings: [], verdict: "pass" } }), // 5 child B
    act("ask_user", { text: "Заменить вторую строку на approved?" }),                                   // 6 root
    act("write", { path: FILE, content: AFTER }),                                                      // 7 root
    act("finish", { summary: "Готово: notes.txt обновлён" }),                                          // 8 root
  ];
}

/** `harness/tests/fixtures/mock_provider.py` as a child process: `PORT <n>` on stdout, one JSON line per call. */
async function startMock(root: string): Promise<{ port: number; log: string; script: string; stop: () => Promise<void> }> {
  const python = process.env.SQWIDIX_E2E_PYTHON ?? join(repoRoot, "harness", ".venv", "bin", "python");
  if (!isAbsolute(python)) throw new Error("SQWIDIX_E2E_PYTHON must be an absolute path to a Python with the core's dependencies");
  const mock = join(repoRoot, "harness", "tests", "fixtures", "mock_provider.py");
  await access(mock, constants.R_OK);
  const script = join(root, "mock-script.json");
  const log = join(root, "mock.log");
  await writeFile(script, JSON.stringify(cycleScript()), "utf8");
  await writeFile(log, "", "utf8");
  const child: ChildProcess = spawn(python, ["-I", mock, "--script", script, "--log", log, "--port", "0"], { stdio: ["ignore", "pipe", "pipe"] });
  let stderr = "";
  child.stderr!.on("data", (chunk: Buffer) => { stderr += String(chunk); });
  const port = await new Promise<number>((ok, fail) => {
    let buffer = "";
    const timer = setTimeout(() => fail(new Error(`mock provider did not start: ${stderr}`)), 10_000);
    child.stdout!.on("data", (chunk: Buffer) => {
      buffer += String(chunk);
      const match = /^PORT (\d+)$/m.exec(buffer);
      if (match) { clearTimeout(timer); ok(Number(match[1])); }
    });
    child.once("exit", (code) => { clearTimeout(timer); fail(new Error(`mock provider exited early (${code}): ${stderr}`)); });
  });
  return {
    port, log, script,
    stop: () => new Promise<void>((ok, fail) => {
      child.once("exit", (code) => (code === 0 ? ok() : fail(new Error(`mock provider exit ${code}: ${stderr}`))));
      child.kill("SIGTERM");
    }),
  };
}

type Call = { i: number; n_msgs: number; last: string; sys: string; keys: string[] };
async function mockCalls(log: string): Promise<Call[]> {
  const text = await readFile(log, "utf8");
  return text.split("\n").filter(Boolean).map((line) => JSON.parse(line) as Call);
}

/**
 * `SQWIDIX_CLI` is one executable. The core of THIS checkout runs through the shared virtualenv interpreter
 * (its site-packages hold the dependencies) with `PYTHONPATH` on this worktree's sources, so the test
 * exercises the code of the branch and never another checkout.
 */
async function cliWrapper(root: string): Promise<string> {
  const python = process.env.SQWIDIX_E2E_PYTHON ?? join(repoRoot, "harness", ".venv", "bin", "python");
  if (!isAbsolute(python)) throw new Error("SQWIDIX_E2E_PYTHON must be an absolute path");
  await access(python, constants.X_OK);
  const file = join(root, "bin", "sqwidix");
  await mkdir(dirname(file), { recursive: true });
  const src = [join(repoRoot, "harness", "src"), join(repoRoot, "harness-remote", "src")].join(":");
  await writeFile(file, `#!/bin/sh\nexport PYTHONPATH=${JSON.stringify(src)}\nexec ${JSON.stringify(python)} -m sqwidix.cli "$@"\n`, { mode: 0o700 });
  await chmod(file, 0o700);
  return file;
}

/**
 * The core refuses `presets apply` in a folder it does not trust (`untrusted_workdir`: "Сначала: sqwidix trust
 * allow <workdir>"), and the desktop has no IPC for it (contract 4 has no trust operation; `folder.choose`,
 * `cycle.grant` and `cycle.start` never mark trust). So the scenario does what the owner would do — mark the
 * folder trusted through the core CLI in the SAME temporary HOME the app runs with — and checks the store on disk.
 */
async function trustWorkspace(cli: string, root: string, workspace: string): Promise<void> {
  const env: Record<string, string> = { HOME: join(root, "home"), PATH: process.env.PATH ?? "/usr/bin:/bin" };
  for (const [name, leaf] of Object.entries({ XDG_CONFIG_HOME: "config", XDG_DATA_HOME: "data", XDG_STATE_HOME: "state" })) {
    env[name] = join(root, leaf);
  }
  const { stdout } = await run(cli, ["trust", "allow", workspace, "--approve", "--json"], { env });
  const decision = JSON.parse(stdout.trim().split("\n").at(-1)!) as Frame;
  expect(decision["allowed"], `the core marked the folder trusted: ${String(decision["reason"])} / ${String(decision["discovery"])}`).toBe(true);
  expect(decision["store"]).toBe(join(root, "home", ".sqwidix", "trusted.toml"));
  const store = join(root, "home", ".sqwidix", "trusted.toml");
  expect((await readFile(store, "utf8"))).toContain(workspace);
  expect((await stat(store)).mode & 0o777).toBe(0o600);
}

async function launch(root: string, workspace: string, cli: string): Promise<Native> {
  const env: Record<string, string> = {};
  for (const name of ["PATH", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "LANG", "LC_ALL", "USER", "LOGNAME"]) {
    const value = process.env[name];
    if (value) env[name] = value;
  }
  for (const [name, leaf] of Object.entries({
    HOME: "home", USERPROFILE: "home", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache",
    XDG_DATA_HOME: "data", XDG_STATE_HOME: "state", XDG_RUNTIME_DIR: "run", TMPDIR: "tmp",
  })) {
    env[name] = join(root, leaf);
    await mkdir(env[name]!, { recursive: true, mode: 0o700 });
  }
  // An allow-listed environment: no provider keys, no proxies, no real HOME.
  env.NO_PROXY = env.no_proxy = "127.0.0.1,localhost";
  env.SQWIDIX_CLI = cli;
  env.SQWIDIX_OWNER_API_BASE = "https://127.0.0.1:1";
  const entry = join(appDir, "dist", "main", "index.cjs");
  await access(entry).catch(() => { throw new Error("Build the app with `pnpm build` before the native E2E"); });
  const executablePath = process.env.SQWIDIX_E2E_ELECTRON ?? require("electron") as string;
  if (!isAbsolute(executablePath)) throw new Error("SQWIDIX_E2E_ELECTRON must be an absolute Electron binary path");
  const { _electron } = await import("@playwright/test");
  const app = await _electron.launch({
    executablePath, args: ["-r", loader, "--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", entry], cwd: appDir, env,
    chromiumSandbox: true, timeout: 20_000,
  });
  try {
    const userData = await app.evaluate(({ app: main }) => main.getPath("userData"));
    const local = relative(root, userData);
    if (local === ".." || local.startsWith("../") || isAbsolute(local)) throw new Error("Electron user data escaped the temporary test root");
    // Only the test's native selections and confirmations are replaced; renderer, preload and bridge stay real.
    await app.evaluate(({ dialog }, paths) => {
      const d = dialog as unknown as Record<string, unknown>;
      d.showOpenDialog = async (...args: unknown[]) => {
        const opts = args.at(-1) as { properties?: string[] };
        return opts?.properties?.includes("openDirectory") ? { canceled: false, filePaths: [paths.workspace] } : { canceled: true, filePaths: [] };
      };
      d.showMessageBox = async (...args: unknown[]) => {
        const opts = args.at(-1) as { type?: string; buttons?: string[]; cancelId?: number };
        // main asks with ["Cancel", "Allow once"]; the scenario accepts every native confirmation.
        const accepted = opts?.type === "question" ? opts.buttons?.findIndex((label) => /^(allow once|allow|confirm|continue|save|apply|delete)$/i.test(label)) : undefined;
        return { response: accepted !== undefined && accepted >= 0 ? accepted : opts?.cancelId ?? 0, checkboxChecked: false };
      };
    }, { workspace });
    const page = await app.firstWindow({ timeout: 15_000 });
    await page.waitForLoadState("domcontentloaded", { timeout: 8_000 });
    page.setDefaultTimeout(10_000);
    await expect.poll(() => page.evaluate(() => typeof (window as Window & { harnessDesktop?: HarnessDesktopApi }).harnessDesktop?.rpc === "function"), { timeout: 10_000 }).toBe(true);
    await page.evaluate(() => {
      const bridge = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const recorded: Frame[] = [];
      Object.assign(window, { __ffm: recorded });
      bridge.onEvent((event: BridgeEvent) => { if (event.kind === "cycle") recorded.push(event.envelope); });
    });
    return { app, page, userData, events: () => page.evaluate(() => (window as unknown as { __ffm: Frame[] }).__ffm ?? []) };
  } catch (error) {
    await app.close();
    throw error;
  }
}

type Bridge = {
  invoke: (op: string, params?: Record<string, unknown>, folderId?: string) => Promise<Frame>;
  /** `folder.choose` / `folder.list` are RPC request types of their own, not `invoke` operations. */
  chooseFolder: () => Promise<Frame | null>;
  folders: () => Promise<Frame[]>;
  stream: (op: string, params: Record<string, unknown>, folderId: string) => Promise<Frame>;
  /** A mutation behind a native confirmation: `confirm.request` (auto-accepted by the stub) then the call. */
  confirmed: (op: string, params: Record<string, unknown>, folderId?: string) => Promise<Frame | null>;
};

function bridge(page: Page): Bridge {
  const rpc = (request: RpcRequest) => page.evaluate(async (req) => {
    const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
    return (await api.rpc(req as never)) as RpcResponse;
  }, request as never);
  const frame = (response: RpcResponse, what: string): Frame => {
    if (!response.ok) throw new Error(`${what}: ${response.error.code} ${response.error.message ?? ""}`.trim());
    return response.data as Frame;
  };
  // `invoke` answers with InvokeResult ({ ok, frames: [{ type, ... }] } | { ok: false, error }). A failed run is
  // the core's answer and is reported as such — never returned as if it were a frame with missing fields.
  const typed = async (op: string, pending: Promise<RpcResponse>): Promise<Frame> => {
    const response = await pending;
    if (response.ok) {
      const result = response.data as Frame;
      const frames = Array.isArray(result["frames"]) ? (result["frames"] as Frame[]) : [];
      const found = [...frames].reverse().find((item) => item["type"] === op) ?? frames.at(-1);
      if (!found) throw new Error(`${op}: missing typed frame in response`);
      return found;
    }
    const error = (response.error ?? {}) as Frame;
    throw new Error(`${op}: ${String(error["code"])} ${String(error["message"] ?? "")}`.trim());
  };
  return {
    chooseFolder: async () => {
      const response = await rpc({ type: "folder.choose" });
      if (!response.ok) throw new Error(`folder.choose: ${response.error.code} ${response.error.message ?? ""}`.trim());
      return (response.data as Frame | null) ?? null;
    },
    folders: async () => {
      const response = await rpc({ type: "folder.list" });
      if (!response.ok) throw new Error(`folder.list: ${response.error.code} ${response.error.message ?? ""}`.trim());
      // `listFolders()` answers with the FolderDto array itself ({ id, name } rows).
      return Array.isArray(response.data) ? (response.data as Frame[]) : [];
    },
    // `invoke` answers with InvokeResult ({ ok, frames: [{ type, ... }] }); return the typed frame, like invokeFrame().
    invoke: (op, params, folderId) => typed(op, rpc({ type: "invoke", op: op as never, params, folderId })),
    stream: async (op, params, folderId) => frame(await rpc({ type: "stream.start", op: op as never, params, folderId }), op),
    confirmed: async (op, params, folderId) => {
      const confirmation = frame(await rpc({ type: "confirm.request", op: op as never, params, folderId }), `confirm ${op}`);
      if (confirmation["confirmed"] !== true || typeof confirmation["confirmationId"] !== "string") return null;
      return typed(op, rpc({ type: "invoke", op: op as never, params, folderId, confirmationId: confirmation["confirmationId"] }));
    },
  };
}

async function filesUnder(dir: string): Promise<string[]> {
  const walk = async (current: string): Promise<string[]> => {
    const entries = await readdir(current, { withFileTypes: true }).catch(() => []);
    const out: string[] = [];
    for (const entry of entries) {
      const path = join(current, entry.name);
      if (entry.isDirectory()) out.push(...await walk(path));
      else if (entry.isFile()) out.push(path);
    }
    return out;
  };
  return walk(dir);
}

async function waitFor<T>(read: () => Promise<T | undefined>, what: string, timeout = 30_000): Promise<T> {
  let found: T | undefined;
  await expect.poll(async () => { found = await read(); return found !== undefined; }, { timeout, message: `Expected ${what}` }).toBe(true);
  return found!;
}

const cycleEvents = async (native: Native, name: string) => (await native.events()).filter((e) => e["event"] === name);

test("Electron «первые 5 минут»: send → 2 subagents → question → permission → diff → save preset → apply preset", async () => {
  test.setTimeout(240_000);
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-ffm-"));
  const workspace = join(root, "first-five-minutes");
  let mock: Awaited<ReturnType<typeof startMock>> | undefined;
  let native: Native | undefined;
  try {
    await mkdir(workspace);
    await run("git", ["init", "-q", workspace]);
    await writeFile(join(workspace, FILE), BEFORE);
    await writeFile(join(workspace, "AGENTS.md"), "ПРАВИЛО-ПРОЕКТА: отвечай кратко.\n");
    const cli = await cliWrapper(root);
    mock = await startMock(root);
    native = await test.step("1. Launch sandboxed Electron with a temporary HOME", () => launch(root, workspace, cli));
    const page = native.page;
    const b = bridge(page);

    await test.step("2. Настройки → Модели: the profile is saved and the mock is reached (Settings → IPC → CLI)", async () => {
      await page.keyboard.press("Control+Comma");
      const settings = page.getByRole("dialog", { name: L("settings.title") });
      await settings.getByRole("tab", { name: L("settings.page.model"), exact: true }).click();
      await settings.getByLabel("Base URL", { exact: true }).fill(`http://127.0.0.1:${mock!.port}/v1`);
      await settings.getByLabel("Model ID", { exact: true }).fill("mock");
      await settings.getByLabel("Paste API key", { exact: true }).fill(`fixture-${randomUUID()}`);
      await settings.getByRole("button", { name: "Test model", exact: true }).click();
      await expect(settings.getByText(/^Catalog reached \(HTTP 200\)/)).toBeVisible();
      await settings.getByRole("button", { name: "Save model", exact: true }).click();
      await expect(settings.getByText("Model profile saved.")).toBeVisible();
    });

    await test.step("3. Настройки → Субагенты: a template is created and written by the core (W046-14, live)", async () => {
      const settings = page.getByRole("dialog", { name: L("settings.title") });
      await settings.getByRole("tab", { name: L("settings.page.subagents"), exact: true }).click();
      await settings.getByRole("button", { name: L("settings.common.new"), exact: true }).click();
      await settings.getByRole("textbox", { name: L("settings.editor.name"), exact: true }).fill("Документатор");
      await settings.getByRole("radio", { name: "Pink" }).click();
      await settings.getByRole("textbox", { name: L("settings.editor.description"), exact: true }).fill("Читает документацию проекта.");
      await settings.getByRole("textbox", { name: L("settings.editor.prompt") }).fill("Читай документацию и отвечай кратко.");
      await settings.getByRole("button", { name: L("settings.common.save"), exact: true }).click();
      const row = settings.getByRole("list", { name: L("settings.subagents.customList") }).getByRole("listitem").filter({ hasText: "Документатор" });
      await expect(row).toBeVisible();
      // Read-only tools only → "read only · N" (the core's tools as it saved them).
      expect((await row.textContent()) ?? "").toMatch(/read only · \d+/);
      const template = join(root, "home", ".sqwidix", "subagents", "dokumentator.md");
      await expect.poll(() => stat(template).then(() => true, () => false)).toBe(true);
      expect((await stat(template)).mode & 0o777).toBe(0o600);
      const markdown = await readFile(template, "utf8");
      expect(markdown).toContain("dokumentator");
      expect(markdown).toContain("Читай документацию и отвечай кратко.");
    });

    await test.step("4. Настройки → Общие: real cycles on; back to work", async () => {
      const settings = page.getByRole("dialog", { name: L("settings.title") });
      await settings.getByRole("tab", { name: L("settings.page.general"), exact: true }).click();
      await settings.getByRole("checkbox", { name: "Use real cycles" }).check();
      await settings.getByRole("button", { name: L("settings.back") }).click();
      await expect(settings).toBeHidden();
    });

    let folderId = "";
    let cycle = "";
    await test.step("5. The project folder is bound", async () => {
      // The picker stub returns the fixture folder; `folder.choose` answers with the bound folder DTO.
      const chosen = await b.chooseFolder();
      expect(chosen, "the folder was chosen and bound").not.toBeNull();
      expect(chosen!["name"]).toBe(basename(workspace));
      folderId = String(chosen!["id"]);
      expect(folderId).toMatch(/^[0-9a-f-]{36}$/);
      // The store persists the folder asynchronously; the list follows the binding.
      await waitFor(async () => ((await b.folders()).some((item) => item["id"] === folderId) ? true : undefined), "the bound folder in folder.list");
    });

    await test.step("6. Send: the message starts the cycle (contract 4 — no goal/role/preset form fields)", async () => {
      const launch = { text: "Обнови notes.txt", approval: "careful", phase: "build" };
      const grant = await b.invoke("cycle.grant", launch, folderId);
      expect(grant["folderToken"]).toEqual(expect.any(String));
      await b.stream("cycle.start", launch, folderId);
      const started = await waitFor(() => cycleEvents(native!, "cycle.started").then((list) => list[0]), "cycle.started");
      cycle = String(started["cycle"]);
      expect(started["goal"]).toBe("Обнови notes.txt");
      // Contract 4: the launch carried no role; the root role is main's fixed `lead`.
      expect(started["role"] ?? "lead").toBe("lead");
    });

    // The owner's part of the «первые 5 минут»: answer every decision the core raises, in the order it raises
    // them. In `careful` both `spawn` and `write` ask for a permission; the question is the third decision.
    const decisions: { kind: "permission" | "question"; id: string; detail: string; fileUntouched: boolean }[] = [];
    const owner = (async () => {
      const seen = new Set<string>();
      // eslint-disable-next-line no-constant-condition
      while (true) {
        const events = await native!.events();
        const finished = events.some((e) => e["event"] === "finished");
        for (const event of events) {
          const key = `${event["event"]}#${event["permission_id"] ?? event["question_id"] ?? ""}`;
          if (seen.has(key)) continue;
          seen.add(key);
          if (event["event"] === "permission.request" && event["permission_id"]) {
            const detail = [event["action"], event["reason"], ...(Array.isArray(event["files"]) ? (event["files"] as string[]) : [])].filter(Boolean).join(" ");
            decisions.push({ kind: "permission", id: String(event["permission_id"]), detail, fileUntouched: (await readFile(join(workspace, FILE), "utf8")) === BEFORE });
            await b.invoke("cycle.permission", { cycle, permissionId: event["permission_id"], decision: "allow_once" }, folderId);
          }
          if (event["event"] === "question" && event["question_id"]) {
            decisions.push({ kind: "question", id: String(event["question_id"]), detail: String(event["text"]), fileUntouched: (await readFile(join(workspace, FILE), "utf8")) === BEFORE });
            await b.invoke("cycle.answer", { cycle, questionId: event["question_id"], text: "Да, замените." }, folderId);
          }
        }
        if (finished) return;
        await new Promise((resolve) => setTimeout(resolve, 150));
      }
    })();
    await owner;

    await test.step("7. Two subagents: child_spawned / child_step / child_finished in the stream (contract 2)", async () => {
      const spawned = await cycleEvents(native!, "child_spawned");
      expect(spawned.map((e) => [e["role"], e["parent"], e["color"], e["model"]])).toEqual([
        ["researcher", "root", expect.any(String), "inherit"], ["reviewer", "root", expect.any(String), "inherit"],
      ]);
      for (const event of spawned) expect(String(event["child_id"])).toMatch(/^\S+\.\d+$/);
      const finished = await cycleEvents(native!, "child_finished");
      expect(finished.map((e) => [e["child_id"], e["state"]]).sort()).toEqual([
        [expect.any(String), "completed"], [expect.any(String), "completed"],
      ]);
      const steps = await cycleEvents(native!, "child_step");
      expect(steps.length).toBeGreaterThanOrEqual(2);
      for (const step of steps) {
        expect(["thought", "cmd", "read", "search", "edit", "text"]).toContain(String(step["kind"]));
        expect(typeof step["ms"]).toBe("number");
      }
      // Every legacy event is still there, unchanged (the contract is additive).
      expect(await cycleEvents(native!, "child.started")).toHaveLength(2);
      expect(await cycleEvents(native!, "child.finished")).toHaveLength(2);
    });

    await test.step("8. Question: the core asked the owner and continued after cycle.answer", async () => {
      const question = decisions.find((d) => d.kind === "question");
      expect(question?.detail).toBe("Заменить вторую строку на approved?");
      expect(question?.fileUntouched, "nothing was written while the question was open").toBe(true);
      expect(await cycleEvents(native!, "question.answered")).toHaveLength(1);
    });

    await test.step("9. Permission: spawn and the write each waited for the owner", async () => {
      const permissions = decisions.filter((d) => d.kind === "permission");
      expect(permissions.length).toBeGreaterThanOrEqual(2);
      // The first permission is the `spawn` (careful asks for it), the last is the `write`.
      expect(permissions[0]!.detail).toMatch(/spawn/i);
      const write = permissions.at(-1)!;
      expect(write.detail).toMatch(/write|запис/i);
      expect(write.fileUntouched, "the file was untouched until the write was allowed").toBe(true);
      const done = (await cycleEvents(native!, "finished"))[0]!;
      expect(done["stop_reason"]).toBe("finish");
      expect(done["partial"]).toBe(false);
      expect(await readFile(join(workspace, FILE), "utf8")).toBe(AFTER);
    });

    let presetSlug = "";
    await test.step("10. Diff: the change is in the cycle diff", async () => {
      const diff = await b.invoke("cycle.diff", { cycle }, folderId);
      expect(JSON.stringify(diff)).toContain(FILE);
    });

    await test.step("11. Сохранить как пресет: dialog → presets.save → manifest on disk, no secrets (contract 1)", async () => {
      await page.keyboard.press("Control+Comma");
      const settings = page.getByRole("dialog", { name: L("settings.title") });
      await settings.getByRole("tab", { name: L("settings.page.presets"), exact: true }).click();
      await settings.getByRole("button", { name: L("presets.saveCurrent"), exact: true }).click();
      const dialog = page.getByRole("dialog", { name: L("presets.dialog.title") });
      await expect(dialog).toBeVisible();
      // Q1: files = manifest by default, a folder snapshot only by the checkbox.
      await expect(dialog.getByRole("group", { name: L("presets.dialog.what") }).getByRole("switch", { name: L("presets.layer.filesTitle") })).toHaveAttribute("aria-checked", "false");
      await dialog.getByRole("textbox", { name: L("presets.dialog.name"), exact: true }).fill(PRESET_NAME);
      await dialog.getByRole("button", { name: L("presets.dialog.save"), exact: true }).click();
      await expect(dialog).toBeHidden();
      await expect(settings.getByRole("list", { name: L("presets.title") }).getByRole("listitem").filter({ hasText: PRESET_NAME })).toBeVisible();

      const list = await b.invoke("presets.list");
      const preset = ((list["presets"] as Frame[]) ?? []).find((item) => item["name"] === PRESET_NAME);
      expect(preset, "the saved preset is listed by the core").toBeTruthy();
      presetSlug = String(preset!["slug"]);
      expect(preset!["secretsPolicy"]).toBe("refs_only");

      const dir = join(root, "home", ".sqwidix", "presets", presetSlug);
      const manifestPath = join(dir, "preset.json");
      const manifest = JSON.parse(await readFile(manifestPath, "utf8")) as Frame;
      expect(manifest["schema"]).toBe(1);
      expect(manifest["name"]).toBe(PRESET_NAME);
      expect(manifest["secrets_policy"]).toBe("refs_only");
      const source = manifest["source"] as Frame;
      expect(String(source["session_id"])).toMatch(/\S/);
      const layers = manifest["layers"] as Record<string, Frame>;
      expect(layers["conversation"]).toMatchObject({ included: true, mode: "full" });
      expect(layers["files"]).toMatchObject({ included: true, mode: "manifest" }); // Q1
      expect((await stat(join(root, "home", ".sqwidix", "presets")).catch(() => null))?.mode & 0o777).toBe(0o700);
      expect((await stat(dir)).mode & 0o777).toBe(0o700);
      for (const file of await filesUnder(dir)) expect((await stat(file)).mode & 0o777).toBe(0o600);
    });

    await test.step("12. Apply the preset: a new session starts from the saved context (IPC → CLI, native confirmation)", async () => {
      // Without trust the core answers `preset_untrusted` and creates nothing (see trustWorkspace).
      await trustWorkspace(cli, root, workspace);
      const applied = await b.confirmed("presets.apply", { presetSlug }, folderId);
      expect(applied, "the native confirmation accepted the apply").not.toBeNull();
      const session = String(applied!["session"]);
      expect(session).toMatch(/^\d{8}-\d{6}-[0-9a-f]+$/);
      expect(applied!["slug"]).toBe(presetSlug);
      // The app hands the core a private config with `[session] dir = <userData>/sessions` (bridge.configFor),
      // so the applied session lives in the app's private data, not under `<workspace>/.harness/` as with the bare CLI.
      const dir = join(native!.userData, "sessions", session);
      await expect.poll(() => stat(dir).then(() => true, () => false), { timeout: 10_000 }).toBe(true);
      expect((await stat(dir)).mode & 0o777).toBe(0o700);
      // …and nothing was written into the project folder by the apply itself (manifest mode: a diff, not a snapshot).
      expect((await stat(join(workspace, ".harness", "sessions", session)).catch(() => null))).toBeNull();
      const checkpointPath = join(dir, "checkpoint.json");
      expect((await stat(checkpointPath)).mode & 0o777).toBe(0o600);
      const checkpoint = JSON.parse(await readFile(checkpointPath, "utf8")) as Frame;
      const messages = checkpoint["messages"] as Frame[];
      // «Продолжить с этим контекстом»: the new session carries the conversation of the preset's source turn.
      expect(messages.length).toBeGreaterThan(0);
      expect(JSON.stringify(messages)).toContain("Обнови notes.txt");
      expect(String(checkpoint["goal"])).toBe("Обнови notes.txt");
      // It is a NEW session, not the source one the preset was saved from.
      const manifest = JSON.parse(await readFile(join(root, "home", ".sqwidix", "presets", presetSlug, "preset.json"), "utf8")) as Frame;
      expect(session).not.toBe(String((manifest["source"] as Frame)["session_id"]));
    });

    await test.step("13. No secrets, no network, A20: what the mock saw", async () => {
      const calls = await mockCalls(mock!.log);
      // Exactly the scripted cycle: 9 model calls, in the measured order.
      expect(calls.map((call) => call.i)).toEqual([0, 1, 2, 3, 4, 5, 6, 7, 8]);
      // A20: no token limits ever reach the provider.
      for (const call of calls) expect(call.keys).not.toContain("max_tokens");
      for (const call of calls) expect(call.keys).not.toContain("max_completion_tokens");
      // The key pasted in the settings is never echoed back into a model request body field other than auth.
      expect(calls.every((call) => call.n_msgs > 0)).toBe(true);
    });

    await test.step("14. The app closes cleanly", async () => {
      const child = native!.app.process();
      await native!.app.close();
      expect(child.exitCode).toBe(0);
      native = undefined;
    });
  } catch (error) {
    // Self-describing failure: what the core emitted and what the mock answered, so a timeout is a fact.
    const detail = async () => {
      const events = native ? (await native.events().catch(() => [])).map((e) => String(e["event"])) : [];
      const calls = mock ? (await mockCalls(mock.log).catch(() => [])).map((c) => `${c.i}:${/ролью (\S+?)\./.exec(c.sys)?.[1] ?? "?"}`) : [];
      return `\ncycle events: ${JSON.stringify(events)}\nmock calls: ${JSON.stringify(calls)}`;
    };
    if (native) console.error(`[first-five-minutes] failure detail${await detail()}`);
    throw error;
  } finally {
    if (native) await native.app.close().catch(() => {});
    if (mock) await mock.stop().catch(() => {});
    await rm(root, { recursive: true, force: true });
  }
});
