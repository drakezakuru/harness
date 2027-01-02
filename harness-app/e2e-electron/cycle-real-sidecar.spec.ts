import { _electron, expect, test, type ElectronApplication, type Page } from "@playwright/test";
import { execFile, execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { access, chmod, mkdir, mkdtemp, readFile, readdir, realpath, rm, stat, writeFile } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { createRequire } from "node:module";
import { createServer as tcpServer, type Socket } from "node:net";
import { tmpdir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { BridgeEvent, HarnessDesktopApi } from "../src/shared/ipc";

const here = dirname(fileURLToPath(import.meta.url));
const appDir = resolve(here, "..");
const require = createRequire(import.meta.url);
const fromTest = createRequire(require.resolve("@playwright/test/package.json"));
const fromPlaywright = createRequire(fromTest.resolve("playwright/package.json"));
// Playwright 1.65's explicit executablePath branch does not preload its own
// Electron bootstrap. Resolve the installed, pinned loader across pnpm links.
const loader = join(dirname(fromPlaywright.resolve("playwright-core/package.json")), "lib", "server", "electron", "loader.js");
const file = "message.txt";
const initial = "original fixture wording\n";
const updated = "approved fixture wording\n";
const interim = "interim fixture wording\n";
const firstWrite = "first approved fixture wording\n";
const revision = "Revise the plan to change only the first line of message.txt.";
const answer = "Use the approved fixture wording.";
const editGoal = `Change only ${file} to contain exactly one line: approved fixture wording. Do not run commands, access the network, or change any other file. For the plan, list only ${file}.`;
const pauseGoal = "Ask the owner to confirm the fixture wording before continuing this read-only review.";

type Profile = { baseUrl: string; model: string; keyFile?: string; paste?: string };
type Frame = Record<string, unknown>;
type Reply = { action: string; params: Frame; expects?: string; beforeSend?: () => Promise<void> };
type NativeSession = { app: ElectronApplication; page: Page; userData: string; events: () => Promise<Frame[]>; launchAgain: () => Promise<void> };

declare global {
  interface Window { __sqwidixObservedCycleEvents?: Frame[] }
}

const finish = (summary: string, files?: string[]): Reply => ({
  action: "finish", params: { summary, ...(files ? { report: { files_planned: files, risks: [] } } : {}) },
});
const question = (text: string): Reply => ({ action: "ask_user", params: { text } });

const planWrite = (summary: string, files: string[], expects?: string): Reply => ({
  action: "plan_write",
  params: { plan: `# ${summary}\n\n- Update ${files.join(", ")}`, summary, files_planned: files, risks: [], checks: [] },
  ...(expects ? { expects } : {}),
});

async function localModel(initialReplies?: Reply[], authDenied = false) {
  const fakeKey = `fixture-model-${randomUUID()}`;
  const model = "native-fixture-model";
  const replies: Reply[] = initialReplies ?? [
    planWrite("Fixture initial plan", [file], "PLAN MODE"),
    planWrite("Fixture revised plan", [file], revision),
    { ...question("Which fixture wording should be used?"), expects: "Owner-approved plan" },
    { action: "write", params: { path: file, content: firstWrite }, expects: answer },
    { action: "write", params: { path: file, content: interim } },
    { action: "write", params: { path: file, content: updated } },
    finish("Fixture edit completed"),
  ];
  const calls: string[] = [];
  const problems: string[] = [];
  const failures = { enabled: false };
  const fallbackModel = "native-fallback-model";
  let foundModels = 0;
  const send = (res: ServerResponse, code: number, body: object) => {
    res.writeHead(code, { "Content-Type": "application/json" });
    res.end(JSON.stringify(body));
  };
  const server = createServer((req, res) => {
    void handle(req, res).catch(() => {
      problems.push("Malformed mock provider request");
      if (!res.headersSent) send(res, 400, {});
    });
  });
  async function handle(req: IncomingMessage, res: ServerResponse) {
    const fallback = req.url === "/fallback/v1/chat/completions";
    if (!fallback && req.headers.authorization !== `Bearer ${fakeKey}`) {
      problems.push("Model request missing fixture authorization");
      send(res, 401, {});
      return;
    }
    if (req.method === "GET" && req.url === "/v1/models") {
      foundModels++;
      send(res, 200, { object: "list", data: [{ id: model, object: "model" }] });
      return;
    }
    if (req.method !== "POST" || (!fallback && req.url !== "/v1/chat/completions")) {
      problems.push("Unexpected mock provider route");
      send(res, 404, {});
      return;
    }
    let body = "";
    for await (const chunk of req) {
      body += String(chunk);
      if (body.length > 1_000_000) throw new Error("Request too large");
    }
    const data = JSON.parse(body) as { model?: string; messages?: { content?: string }[] };
    if (Object.keys(data).some(k => ["max_tokens", "max_completion_tokens", "max_output_tokens"].includes(k))) {
      problems.push("Unexpected model budget field");
      send(res, 400, {});
      return;
    }
    if (authDenied && !fallback) {
      calls.push("denied");
      send(res, 401, { error: { code: "access_denied", message: "Synthetic light route refusal" } });
      return;
    }
    if (!fallback && failures.enabled) {
      send(res, 429, { error: { code: "insufficient_quota" } });
      return;
    }
    if (!fallback && data.model === model && data.messages?.at(-1)?.content?.includes("Side fixture question?")) {
      send(res, 200, { choices: [{ message: { content: "Independent side fixture answer." } }] });
      return;
    }
    const next = replies.shift();
    if (data.model !== (fallback ? fallbackModel : model) || !next || !Array.isArray(data.messages) ||
        (next.expects && !data.messages.some(message => message.content?.includes(next.expects!)))) {
      problems.push("Unexpected model, call count, or phase input");
      send(res, 400, {});
      return;
    }
    if (next.beforeSend) await next.beforeSend();
    calls.push(next.action);
    send(res, 200, {
      choices: [{ message: { content: JSON.stringify({ action: next.action, params: next.params }) } }],
      usage: { prompt_tokens: 23, completion_tokens: 11, total_tokens: 34 },
    });
  }
  await new Promise<void>((ok, fail) => {
    server.once("error", fail);
    server.listen(0, "127.0.0.1", ok);
  });
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("Missing mock provider address");
  return {
    profile: { baseUrl: `http://127.0.0.1:${address.port}/v1`, model, paste: fakeKey },
    failures, fallbackModel, fallbackUrl: `http://127.0.0.1:${address.port}/fallback/v1`,
    fakeKey, calls, problems, replies, hasProbe: () => foundModels > 0,
    close: () => new Promise<void>((ok, reject) => {
      server.close(err => err ? reject(err) : ok());
      server.closeAllConnections();
    }),
  };
}

async function launch(root: string, workspace: string, profile: Profile, extraWorkspace?: string | string[], ownerPort = 1): Promise<NativeSession> {
  const env: Record<string, string> = {};
  for (const name of ["PATH", "DISPLAY", "XAUTHORITY", "LANG", "LC_ALL", "USER", "LOGNAME", "SYSTEMROOT", "WINDIR"]) {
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
  const cli = process.env.SQWIDIX_CLI ?? process.env.HARNESS_CLI ?? resolve(appDir, "../harness/.venv/bin/sqwidix");
  if (!isAbsolute(cli)) throw new Error("HARNESS_CLI must be an absolute path to the installed checkout CLI");
  await access(cli, constants.X_OK);
  env.HARNESS_CLI = cli;
  env.HARNESS_OWNER_API_BASE = `https://127.0.0.1:${ownerPort}`;
  const entry = join(appDir, "dist", "main", "index.cjs");
  await access(entry).catch(() => { throw new Error("Build the app with pnpm run build before the native E2E"); });
  const executablePath = process.env.SQWIDIX_E2E_ELECTRON ?? process.env.HARNESS_E2E_ELECTRON ?? require("electron") as string;
  if (!isAbsolute(executablePath)) throw new Error("SQWIDIX_E2E_ELECTRON must be an absolute Electron binary path");
  const app = await _electron.launch({
    executablePath, args: ["-r", loader, "--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", entry], cwd: appDir, env,
    chromiumSandbox: true, timeout: 20_000,
  });
  try {
    const userData = await app.evaluate(({ app: main }) => main.getPath("userData"));
    const local = relative(root, userData);
    if (local === ".." || local.startsWith(`..${process.platform === "win32" ? "\\" : "/"}`) || isAbsolute(local)) {
      throw new Error("Electron user data escaped the temporary test root");
    }
    // Only replace the test's native selections/consent; keep the renderer, preload and bridge real.
    await app.evaluate(({ dialog }, paths) => {
      const folders = [paths.workspace, ...(Array.isArray(paths.extraWorkspace) ? paths.extraWorkspace : [paths.extraWorkspace])].filter((path): path is string => Boolean(path));
      dialog.showOpenDialog = (async (...args: unknown[]) => {
        const opts = args.at(-1) as { properties?: string[] };
        const selected = opts?.properties?.includes("openDirectory") ? folders.shift()
          : opts?.properties?.includes("openFile") ? paths.keyFile : undefined;
        return selected ? { canceled: false, filePaths: [selected] } : { canceled: true, filePaths: [] };
      }) as typeof dialog.showOpenDialog;
      dialog.showMessageBox = (async (...args: unknown[]) => {
        const opts = args.at(-1) as { type?: string; buttons?: string[]; cancelId?: number };
        const accepted = opts?.type === "question" ? opts.buttons?.findIndex(label => /^(allow once|allow|confirm|continue|save|test)$/i.test(label)) : undefined;
        return { response: accepted !== undefined && accepted >= 0 ? accepted : opts?.cancelId ?? 0, checkboxChecked: false };
      }) as typeof dialog.showMessageBox;
    }, { workspace, extraWorkspace, keyFile: profile.keyFile });
    const page = await app.firstWindow({ timeout: 15_000 });
    await page.waitForLoadState("domcontentloaded", { timeout: 8_000 });
    page.setDefaultTimeout(8_000);
    // The stock preload only exposes this bridge after verifying process.sandboxed.
    // Its isolated-world marker and Node globals must stay out of the page world.
    await expect.poll(() => page.evaluate(() => {
      const bridge = (window as Window & { harnessDesktop?: HarnessDesktopApi }).harnessDesktop;
      return {
        fileRenderer: location.protocol === "file:",
        sandboxedBridge: typeof bridge?.rpc === "function" && typeof bridge?.onEvent === "function",
        preloadIsolated: !Reflect.has(window, "__sqwidixSandboxed"),
        nodeGlobalsHidden: !Reflect.has(window, "require") && !Reflect.has(window, "process"),
      };
    }), { timeout: 10_000 }).toEqual({ fileRenderer: true, sandboxedBridge: true, preloadIsolated: true, nodeGlobalsHidden: true });
    await page.evaluate(() => {
      const bridge = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const recorded: Frame[] = [];
      window.__sqwidixObservedCycleEvents = recorded;
      bridge.onEvent((event: BridgeEvent) => {
        if (event.kind === "cycle") recorded.push({ ...event.envelope, observedMs: performance.now() });
        if (event.kind === "shutdown") recorded.push({ event: "app.shutdown" });
      });
    });
    return {
      app, page, userData, events: () => page.evaluate(() => window.__sqwidixObservedCycleEvents ?? []),
      launchAgain: () => new Promise<void>((ok, fail) => {
        execFile(executablePath, ["--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", entry],
          { cwd: appDir, env, timeout: 10_000, maxBuffer: 64 * 1024 }, error => error ? fail(error) : ok());
      }),
    };
  } catch (error) {
    await app.close();
    throw error;
  }
}

const status = (page: Page) => page.getByRole("region", { name: "Cycle status" });
const preEdit = (page: Page) => page.getByRole("region", { name: "Pre-edit plan review" });
const ownerQuestion = (page: Page) => page.getByRole("region", { name: "Owner question" });
const permission = (page: Page) => page.getByRole("region", { name: "Permission request" });

async function chooseWorkspace(page: Page, workspace: string) {
  const projects = page.getByRole("region", { name: "Projects", exact: true });
  await projects.getByRole("button", { name: "Choose folder", exact: true }).click();
  await expect(projects.getByRole("button", { name: basename(workspace), exact: true })).toHaveAttribute("aria-pressed", "true");
}

async function openCycleDetails(page: Page) {
  if (await status(page).isVisible().catch(() => false)) return;
  const openPane = page.getByRole("button", { name: "Open right pane", exact: true });
  const headerBtn = page.getByRole("button", { name: "Open cycle details", exact: true });
  if (await openPane.isVisible().catch(() => false)) await openPane.click();
  else if (await headerBtn.isVisible().catch(() => false)) await headerBtn.click();
  else {
    await page.getByRole("button", { name: "Task menu", exact: true }).click();
    await page.getByRole("menu", { name: "Task menu", exact: true }).getByRole("button", { name: "Cycle details", exact: true }).click();
  }
  await status(page).waitFor();
}

async function configure(page: Page, workspace: string, profile: Profile, waitWindowS?: string) {
  await chooseWorkspace(page, workspace);
  await page.keyboard.press("Control+Comma");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByRole("tab", { name: "Models & keys", exact: true }).click();
  await settings.getByLabel("Base URL", { exact: true }).fill(profile.baseUrl);
  await settings.getByLabel("Model ID", { exact: true }).fill(profile.model);
  if (waitWindowS) {
    await settings.getByText("Advanced / Reliability", { exact: true }).click();
    await settings.getByLabel("Wait window (s)", { exact: true }).fill(waitWindowS);
  }
  if (profile.paste) await settings.getByLabel("Paste API key", { exact: true }).fill(profile.paste);
  else await settings.getByRole("button", { name: "Choose key file", exact: true }).click();
  await settings.getByRole("button", { name: "Test model", exact: true }).click();
  await expect(settings.getByText(/^Catalog reached \(HTTP 200\)\. Exact Model ID found/)).toBeVisible();
  const modelId = settings.getByRole("textbox", { name: "Model ID", exact: true });
  await settings.getByRole("textbox", { name: "Base URL", exact: true }).focus();
  await page.keyboard.press("Tab");
  await expect(modelId).toBeFocused();
  expect(await modelId.evaluate(field => field.matches(":focus-visible") && parseFloat(getComputedStyle(field).outlineWidth) >= 2)).toBe(true);
  for (const control of [modelId, settings.getByRole("button", { name: "Test model", exact: true })]) {
    const bounds = await control.boundingBox();
    expect(bounds?.height ?? 0).toBeGreaterThanOrEqual(44);
    expect(bounds?.width ?? 0).toBeGreaterThanOrEqual(44);
  }
  await settings.getByRole("button", { name: "Save model", exact: true }).click();
  await expect(settings.getByText("Model profile saved.")).toBeVisible();
  await settings.getByRole("tab", { name: "General & appearance", exact: true }).click();
  await settings.getByRole("checkbox", { name: "Use real cycles" }).check();
  await settings.getByRole("button", { name: /Back to work/ }).click();
}

async function start(page: Page, goal: string, plan: boolean, mode: "ask" | "read_only" = "ask", _minutes = "1", _extra?: string) {
  const modeChip = page.getByRole("button", { name: /^Access mode:/ });
  await modeChip.click();
  const targetMode = plan || mode === "read_only" ? "Plan only" : "Ask before changes";
  await page.getByRole("menu").getByRole("menuitemradio").filter({ hasText: targetMode }).click();
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill(goal);
  await editor.press("Enter");
  await expect(page.locator(".hc-feed")).toBeVisible();
}

async function observed(session: NativeSession, name: string, match: (e: Frame) => boolean = () => true, timeout = 12_000) {
  let found: Frame | undefined;
  try {
    await expect.poll(async () => {
      found = (await session.events()).find(e => e.event === name && match(e));
      return found !== undefined;
    }, { timeout, message: `Expected ${name} from native preload` }).toBe(true);
  } catch (err) {
    const seen = (await session.events()).map(e => ({ event: e.event, reason: e.reason, stop_reason: e.stop_reason, state: e.state, message: e.message }));
    throw new Error(`Expected ${name} from native preload; saw ${JSON.stringify(seen)}`, { cause: err });
  }
  return found!;
}

async function hostPendingPermission(session: NativeSession, cycle: string) {
  return session.page.evaluate(async (cycleId) => {
    const bridge = (window as Window & { harnessDesktop?: HarnessDesktopApi }).harnessDesktop;
    if (!bridge) throw new Error("Missing harnessDesktop bridge");
    const reply = await bridge.rpc({ type: "invoke", op: "cycle.status", params: { cycle: cycleId } });
    if (!reply.ok) throw new Error(`cycle.status failed: ${reply.error.code}`);
    const data = reply.data as { frames?: Array<Record<string, unknown>> } | undefined;
    const row = data?.frames?.[0];
    return row && !Array.isArray(row["cycles"]) ? row["pending_permission"] ?? null : null;
  }, cycle);
}

async function verifyFallbackAndChildren(native: NativeSession, mock: Awaited<ReturnType<typeof localModel>>, previousCycle: unknown) {
  const { page } = native;
  await page.keyboard.press("Control+Comma");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByRole("tab", { name: "Models & keys", exact: true }).click();
  await settings.getByText("Advanced / Reliability", { exact: true }).click();
  await settings.getByLabel("Wait window (s)", { exact: true }).fill("0");
  await settings.getByLabel("Fallback Base URL (optional)", { exact: true }).fill(mock.fallbackUrl);
  await settings.getByLabel("Fallback Model ID (optional)", { exact: true }).fill(mock.fallbackModel);
  await settings.getByRole("button", { name: "Save model", exact: true }).click();
  await expect(settings.getByText("Model profile saved.")).toBeVisible();
  await settings.getByRole("button", { name: /Back to work/ }).click();
  mock.failures.enabled = true;
  mock.replies.push(
    { action: "spawn", params: { role: "reviewer", goal: "Review the fixture wording." } },
    { action: "wait_children", params: {} },
    { action: "finish", params: { summary: "Fixture reviewer finished", report: { findings: [], verdict: "pass" } } },
    finish("Fixture lead finished"),
  );
  const seen = new Set((await native.events()).map(e => e.cycle));
  seen.add(previousCycle);
  await start(page, "Review message.txt using the fallback provider.", false, "ask", "5");
  const fallback = await observed(native, "provider.fallback", e => !seen.has(e.cycle));
  expect(fallback.to_model).toBe(mock.fallbackModel);
  expect(fallback.reason).toBe("quota_exhausted");
  await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
  const child = await observed(native, "child.started", e => e.cycle === fallback.cycle);
  const childDone = await observed(native, "child.finished", e => e.cycle === fallback.cycle && e.child_id === child.child_id);
  expect(childDone.status).toBe("completed");
  expect((await observed(native, "finished", e => e.cycle === fallback.cycle)).stop_reason).toBe("finish");
  await openCycleDetails(page);
  await expect(page.getByTestId("model-wait-banner")).toContainText(mock.fallbackModel);
  await expect(page.getByRole("list", { name: "Subagents" }).getByRole("listitem")).toContainText("Fixture reviewer finished");
}

async function closePausedCycle(session: NativeSession, questionEvent: Frame) {
  expect(typeof questionEvent.session === "string" && questionEvent.session.length > 0).toBe(true);
  const checkpoint = join(session.userData, "sessions", String(questionEvent.session), "checkpoint.json");
  const child = session.app.process();
  await session.app.close();
  expect(child.exitCode).toBe(0);
  if (process.platform !== "win32") expect((await stat(dirname(checkpoint))).mode & 0o022).toBe(0);
  const closed = parseArtifact(await readFile(checkpoint, "utf8"));
  expect(closed.clean_close === true && closed.finished === false).toBe(true);
}

async function resumePausedCycle(session: NativeSession, workspace: string, paused: Frame, timeout = 12_000) {
  const page = session.page;
  await page.getByRole("button", { name: basename(workspace), exact: true }).click();
  await openCycleDetails(page);
  await status(page).getByRole("button", { name: "Resume", exact: true }).click();
  await observed(session, "cycle.resumed", e => e.cycle === paused.cycle);
  const result = await observed(session, "finished", e => e.cycle === paused.cycle, timeout);
  expect(result.partial === false && result.stop_reason === "finish").toBe(true);
}

async function textFiles(dir: string, suffix: string): Promise<string[]> {
  const entries = await readdir(dir, { withFileTypes: true }).catch((error: NodeJS.ErrnoException) => {
    if (error.code === "ENOENT") return [];
    throw error;
  });
  return (await Promise.all(entries.map(entry => {
    const path = join(dir, entry.name);
    return entry.isDirectory() ? textFiles(path, suffix) : entry.isFile() && entry.name.endsWith(suffix) ? [path] : [];
  }))).flat();
}

function parseArtifact(content: string): Frame {
  try {
    const value = JSON.parse(content) as unknown;
    if (typeof value === "object" && value !== null && !Array.isArray(value)) return value as Frame;
  } catch { /* Do not include model-controlled artifact text in exceptions. */ }
  throw new Error("Expected a JSON object from the native artifact");
}

async function verifyArtifacts(session: NativeSession, target: string, cycle: unknown, fakeKey?: string) {
  const page = session.page;
  const sessionsDir = join(session.userData, "sessions");
  await openCycleDetails(page);
  const runStatus = status(page);
  await runStatus.getByRole("button", { name: "View cycle diff", exact: true }).click();
  await expect(page.getByRole("region", { name: "Cycle file changes" }).getByText(file, { exact: true })).toBeVisible();

  const rewind = page.getByRole("region", { name: "Rewind timeline" });
  await rewind.getByRole("button", { name: fakeKey ? "After write #2" : "Before cycle", exact: true }).click();
  await rewind.getByRole("button", { name: "Preview rollback", exact: true }).click();
  const preview = rewind.getByRole("region", { name: "Three-way rollback preview" });
  await expect(preview.getByText(file, { exact: true })).toBeVisible();
  await expect(preview.getByText("safe", { exact: true })).toBeVisible();
  expect(await readFile(target, "utf8")).toBe(updated);
  await preview.getByRole("button", { name: "Apply rollback", exact: true }).click();
  await expect(rewind.getByText("Applied: 1 · Kept: 0", { exact: true })).toBeVisible();
  await expect(rewind.locator(`[data-write-seq="${fakeKey ? 2 : 0}"][data-rollback-target="applied"]`)).toBeVisible();
  expect(await readFile(target, "utf8")).toBe(fakeKey ? interim : initial);

  const exportFormat = runStatus.getByRole("combobox", { name: /^Export format\b/ });
  await exportFormat.selectOption("json");
  await expect(exportFormat).toHaveValue("json");
  await runStatus.getByRole("button", { name: "Export cycle", exact: true }).click();
  const exportBox = runStatus.getByLabel("Cycle export content");
  await expect(exportBox).toBeVisible();
  const exported = await exportBox.inputValue();
  const report = parseArtifact(exported);
  expect(Array.isArray(report.files) && report.files.includes(file)).toBe(true);
  expect(typeof report.summary === "string" && report.summary.length > 0).toBe(true);
  const exports = await textFiles(join(sessionsDir, "exports"), ".json");
  expect(exports).toHaveLength(1);
  expect(basename(exports[0]!).startsWith(`${cycle}-`)).toBe(true);
  expect((await readFile(exports[0]!, "utf8")) === exported).toBe(true);

  await page.keyboard.press("Control+Comma");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByRole("tab", { name: "Data & diagnostics", exact: true }).click();
  await settings.getByRole("button", { name: "Create diagnostics bundle" }).click();
  await expect(settings.getByRole("status").filter({ hasText: "Redacted diagnostics bundle ready:" })).toBeVisible();
  const bundles = await textFiles(join(sessionsDir, "diagnostics"), ".json");
  expect(bundles).toHaveLength(1);
  for (const artifact of [...exports, ...bundles]) {
    const content = await readFile(artifact, "utf8");
    expect((await stat(artifact)).mode & 0o077).toBe(0);
    expect(parseArtifact(content).version).toBe(1);
    expect(/Authorization|(?:HARNESS|SQWIDIX)_API_KEY/.test(content) || (fakeKey && content.includes(fakeKey))).toBeFalsy();
  }
  await settings.getByRole("button", { name: /Back to work/ }).click();
}

async function directS(ownerPort?: number, red = false) {
  const s = JSON.parse(await readFile(join(appDir, "../checks/fixtures/direct-s.json"), "utf8"));
  const root = await mkdtemp(join(await realpath(tmpdir()), "direct-s-"));
  const workspace = join(root, red ? "price-red" : ownerPort ? "price-click" : "price-enter");
  const source = red ? s.after.replace("// 100", "// 101") : s.after;
  const opts = { cwd: workspace, env: { HOME: root, PATH: process.env.PATH }, timeout: 5000, stdio: "pipe" as const };
  const result = finish("S: calc.py + test_calc.py");
  result.beforeSend = async () => {
    // The fixture, not the product or a command from the model, runs the known test.
    expect(await readFile(join(workspace, "calc.py"), "utf8")).toBe(source);
    expect(await readFile(join(workspace, "test_calc.py"), "utf8")).toBe(s.test + s.boundaries);
    const { spawnSync } = await import("node:child_process");
    const check = spawnSync("python3", ["-B", "-m", "unittest", "test_calc"], opts);
    expect(check.status).toBe(red ? 1 : 0);
    expect(check.stderr.toString()).toContain(red ? "177 != 179" : "Ran 4 tests");
    result.params.partial = red;
    result.params.limitations = `python3 -B -m unittest test_calc: exit ${check.status}${red ? " (177 != 179)" : ""}`;
  };
  const mock = await localModel([
    { action: "read", params: { path: "calc.py" }, expects: s.goal },
    { action: "read", params: { path: "test_calc.py" }, expects: "amount // 100" },
    { action: "write", params: { path: "calc.py", content: source }, expects: "test_discount" },
    { action: "write", params: { path: "test_calc.py", content: s.test + s.boundaries } },
    result,
  ]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "calc.py"), s.before);
    await writeFile(join(workspace, "test_calc.py"), s.test);
    native = await launch(root, workspace, mock.profile, undefined, ownerPort);
    const { page } = native;
    await configure(page, workspace, mock.profile);
    await native.app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]!.setSize(920, 700));
    await expect.poll(() => page.evaluate(() => innerWidth)).toBeLessThanOrEqual(920);
    if (ownerPort) {
      await page.getByRole("button", { name: /^Access mode:/ }).click();
      await page.getByRole("menuitemradio").filter({ hasText: "Ask before changes" }).click();
      await page.getByRole("textbox", { name: "Message", exact: true }).fill(s.goal);
      const send = page.getByRole("button", { name: "Send", exact: true });
      await send.evaluate(button => button.addEventListener("click", () => performance.mark("direct-send"), true));
      await send.click();
    } else {
      await page.evaluate(() => document.addEventListener("keydown", e => {
        if (e.key === "Enter") performance.mark("direct-send");
      }, true));
      await start(page, s.goal, false);
    }
    const cycle = (await observed(native, "cycle.started")).cycle;
    for (const [name, content] of [["calc.py", source], ["test_calc.py", s.test + s.boundaries]]) {
      await expect(permission(page)).toContainText(name);
      await permission(page).getByRole("button", { name: "Allow", exact: true }).press("Enter");
      await expect.poll(() => readFile(join(workspace, name), "utf8")).toBe(content);
    }
    const done = await observed(native, "finished", e => e.cycle === cycle);
    expect(done.stop_reason).toBe("finish");
    expect(done.partial).toBe(red);
    expect(mock.calls).toEqual(["read", "read", "write", "write", "finish"]);
    expect(mock.problems).toEqual([]);
    const events = await native.events();
    expect(events.filter(e => e.event === "cycle.started")).toHaveLength(1);
    expect(events.filter(e => /^(question|child|waiting_children)/.test(String(e.event)))).toHaveLength(0);
    const completed = events.filter(e => e.event === "step" && e.phase === "completed" && e.action === "step_done");
    expect(completed.map(e => /: (read|write) ok\b/.exec(String(e.note))?.[1]).filter(Boolean))
      .toEqual(["read", "read", "write", "write"]);
    const startMs = await page.evaluate(() => performance.getEntriesByName("direct-send")[0]!.startTime);
    const timeline = events.filter(e => ["cycle.started", "step", "permission.request", "permission.resolved", "finished"].includes(String(e.event)))
      .map(e => [e.event, e.action, Math.round(Number(e.observedMs) - startMs)]);
    if (!red) {
      execFileSync("python3", ["-B", "-m", "unittest", "test_calc"], opts);
      execFileSync("python3", ["-B", "-c", "from calc import price; assert price(251, 17) == 208 and price(1, 1) == 0"], opts);
    }
    const receipt = page.getByRole("region", { name: "Run receipt" });
    await expect(receipt).toBeVisible();
    for (const text of [basename(workspace), "Local core", "No check results recorded", "Agent report",
      `python3 -B -m unittest test_calc: exit ${red ? 1 : 0}`, "calc.py", "test_calc.py"]) {
      await expect(receipt).toContainText(text);
    }
    if (red) {
      await expect(receipt).toContainText("177 != 179");
      await expect(receipt).toContainText("Review the changes before retrying");
    } else await expect(receipt).not.toContainText("Incomplete");
    expect(await receipt.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
    await receipt.getByRole("button", { name: "2 files changed" }).press("Enter");
    const changes = page.getByRole("region", { name: "Cycle file changes" });
    await expect(changes).toContainText("calc.py");
    await expect(changes).toContainText("test_calc.py");
    expect(events.filter(e => e.event === "step" && e.action === "run_start")).toHaveLength(1);
    expect(events.filter(e => e.event === "finished")).toHaveLength(1);
    if (ownerPort) {
      const configs = await textFiles(join(native.userData, "sessions", "folders"), ".toml");
      expect(configs).toHaveLength(1);
      const configured = (await readFile(configs[0]!, "utf8")).includes(`https://127.0.0.1:${ownerPort}`);
      expect(configured).toBe(true);
      expect(await page.evaluate(() => performance.getEntriesByName("direct-send").length)).toBe(1);
      const checkpoints = await textFiles(join(native.userData, "sessions"), "checkpoint.json");
      expect(checkpoints.some(path => basename(dirname(path)) === done.session)).toBe(true);
    }
    console.log(red ? "P010 Desktop ms" : ownerPort ? "P009 Desktop ms" : "P001 Desktop ms", JSON.stringify(timeline));
  } finally {
    try { await native?.app.close(); }
    finally {
      await mock.close();
      await rm(root, { recursive: true, force: true });
    }
  }
}

test("P017: close a real window mid-S and reopen the same executor without replay", async () => {
  test.skip(process.platform !== "linux", "Linux process and memory observations");
  test.setTimeout(85_000);
  const s = JSON.parse(await readFile(join(appDir, "../checks/fixtures/direct-s.json"), "utf8"));
  const root = await mkdtemp(join(await realpath(tmpdir()), "window-s-"));
  const workspace = join(root, "price-window");
  let release!: () => void;
  let reached = false;
  const gate = new Promise<void>(done => { release = done; });
  const mock = await localModel([
    { action: "read", params: { path: "calc.py" }, expects: s.goal },
    { action: "read", params: { path: "test_calc.py" }, expects: "amount // 100" },
    { action: "write", params: { path: "calc.py", content: s.after }, beforeSend: async () => { reached = true; await gate; } },
    { action: "write", params: { path: "test_calc.py", content: s.test + s.boundaries } },
    finish("S completed once after window reconnect"),
  ]);
  let native: NativeSession | undefined;
  let closed = false;
  const samples: Frame[] = [];
  const processInfo = async (pid: number) => {
    try {
      const text = await readFile(`/proc/${pid}/status`, "utf8");
      const memory = await readFile(`/proc/${pid}/smaps_rollup`, "utf8").catch(() => "");
      return { pid, present: true, state: /^State:\s+(\S+)/m.exec(text)?.[1],
        rssKiB: Number(/^VmRSS:\s+(\d+)/m.exec(text)?.[1] ?? 0),
        pssKiB: Number(/^Pss:\s+(\d+)/m.exec(memory)?.[1] ?? 0),
        fds: (await readdir(`/proc/${pid}/fd`)).length };
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return { pid, present: false };
      throw error;
    }
  };
  const children = async (pid: number): Promise<number[]> => {
    const raw = await readFile(`/proc/${pid}/task/${pid}/children`, "utf8").catch(() => "");
    return raw.trim().split(/\s+/).filter(Boolean).map(Number);
  };
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "calc.py"), s.before);
    await writeFile(join(workspace, "test_calc.py"), s.test);
    native = await launch(root, workspace, mock.profile);
    const { app, page } = native;
    const main = app.process();
    const mainPid = main.pid!;
    const lifetimeFile = join(root, "lifetime.jsonl");
    await app.evaluate(({ app: electronApp }, path) => {
      for (const event of ["before-quit", "will-quit"]) electronApp.on(event, () => {
        process.getBuiltinModule("fs").appendFileSync(path, `${event}\n`, { mode: 0o600 });
      });
    }, lifetimeFile);
    await configure(page, workspace, mock.profile);
    await start(page, s.goal, false);
    const started = await observed(native, "cycle.started");
    await expect.poll(() => reached).toBe(true);
    const rendererPid = await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]!.webContents.getOSProcessId());
    const ownChildren = await children(mainPid);
    const sidecarPids: number[] = [];
    for (const pid of ownChildren) {
      const cmd = await readFile(`/proc/${pid}/cmdline`, "utf8").catch(() => "");
      if (cmd.split("\0").includes("sidecar")) sidecarPids.push(pid);
    }
    expect(sidecarPids).toHaveLength(1);
    samples.push({ phase: "open-running", main: await processInfo(mainPid), renderer: await processInfo(rendererPid), sidecar: await processInfo(sidecarPids[0]!) });
    const closing = page.waitForEvent("close");
    await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]!.close(); });
    await closing;
    await delay(300);
    expect(main.exitCode, "closing a window must not quit its active executor").toBeNull();
    expect(main.signalCode).toBeNull();
    expect(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length)).toBe(0);
    await expect.poll(async () => (await processInfo(rendererPid)).present).toBe(false);
    samples.push({ phase: "closed-running", main: await processInfo(mainPid), renderer: await processInfo(rendererPid), sidecar: await processInfo(sidecarPids[0]!) });
    release();
    await expect.poll(() => mock.calls).toEqual(["read", "read", "write"]);
    // No window means no permission UI, not an implicit owner approval.
    expect(await readFile(join(workspace, "calc.py"), "utf8")).toBe(s.before);
    const reopened = app.waitForEvent("window");
    await native.launchAgain();
    const next = await reopened;
    await next.waitForLoadState("domcontentloaded");
    next.setDefaultTimeout(8_000);
    await expect(permission(next)).toContainText("calc.py");
    const expandTools = next.locator('.hc-feed button[aria-expanded="false"]').filter({ hasText: /^Used .*tools/ });
    if (await expandTools.count()) await expandTools.first().click();
    await expect(next.locator(".hc-feed")).toContainText("шаг 1: read ok");
    await expect(next.locator(".hc-feed")).toContainText("шаг 2: read ok");
    const folders = await next.evaluate(async () => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const result = await api.rpc({ type: "invoke", op: "cycle.status", params: {} });
      if (!result.ok) throw new Error(result.error.code);
      return (result.data as { frames: Frame[] }).frames[0]!;
    });
    const same = (folders.cycles as Frame[]).find(row => row.cycle === started.cycle)!;
    expect(same).toMatchObject({ cycle: started.cycle, generation: started.generation, session: started.session });
    await permission(next).getByRole("button", { name: "Allow", exact: true }).click();
    await expect.poll(() => readFile(join(workspace, "calc.py"), "utf8")).toBe(s.after);
    await expect(permission(next)).toContainText("test_calc.py");
    await permission(next).getByRole("button", { name: "Allow", exact: true }).click();
    await expect(next.getByText("S completed once after window reconnect", { exact: true })).toBeVisible();
    await expect(next.getByRole("region", { name: "Run receipt" })).toContainText("price-window");
    expect(await readFile(join(workspace, "test_calc.py"), "utf8")).toBe(s.test + s.boundaries);
    execFileSync("python3", ["-B", "-m", "unittest", "test_calc"], { cwd: workspace, env: { HOME: root, PATH: process.env.PATH }, timeout: 5000, stdio: "pipe" });
    expect(mock.calls).toEqual(["read", "read", "write", "write", "finish"]);
    expect(mock.problems).toEqual([]);
    const journal = await readFile(join(native.userData, "sessions", String(started.session), "session.jsonl"), "utf8");
    const rows = journal.trim().split("\n").map(line => JSON.parse(line) as Frame);
    expect(rows.filter(row => row.kind === "start")).toHaveLength(1);
    expect(rows.filter(row => row.kind === "resume")).toHaveLength(0);
    expect(rows.filter(row => row.kind === "tool_intent" && row.status === "completed" && row.tool === "intent:write")).toHaveLength(2);
    await expect.poll(async () => (await processInfo(sidecarPids[0]!)).present).toBe(false);
    samples.push({ phase: "reopened-finished", main: await processInfo(mainPid), renderer: await processInfo(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0]!.webContents.getOSProcessId())), sidecar: await processInfo(sidecarPids[0]!) });
    await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]!.close(); });
    await expect.poll(async () => (await readFile(lifetimeFile, "utf8").catch(() => "")).includes("will-quit"), { timeout: 12_000 }).toBe(true);
    // Playwright's inspector can hold the already-quit Node process until transport cleanup.
    await app.close();
    closed = true;
    await expect.poll(() => main.exitCode, { timeout: 12_000 }).toBe(0);
    await expect.poll(async () => (await processInfo(sidecarPids[0]!)).present).toBe(false);
    samples.push({ phase: "closed-finished", main: await processInfo(mainPid), sidecar: await processInfo(sidecarPids[0]!) });
    console.log("P017 native observations", JSON.stringify(samples));
    if (process.env.SQWIDIX_WINDOW_PROFILE) await writeFile(process.env.SQWIDIX_WINDOW_PROFILE, `${JSON.stringify({ schema: 1, samples }, null, 2)}\n`, { mode: 0o600, flag: "wx" });
  } finally {
    release();
    try { if (native && !closed) await native.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P017: finish while no window is open releases the executor and retains its receipt", async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "window-final-"));
  const workspace = join(root, "finish-headless");
  let release!: () => void;
  let waiting = false;
  const gate = new Promise<void>(done => { release = done; });
  const result = finish("Completed with no window");
  result.params.partial = true;
  result.params.limitations = "Synthetic integration check was not run";
  result.beforeSend = async () => { waiting = true; await gate; };
  const mock = await localModel([{ action: "read", params: { path: "message.txt" } }, result]);
  let native: NativeSession | undefined;
  let closed = false;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    native = await launch(root, workspace, mock.profile);
    const { app, page, userData } = native;
    const lifetime = join(root, "quit.jsonl");
    await app.evaluate(({ app: main }, path) => { main.once("will-quit", () => {
      process.getBuiltinModule("fs").appendFileSync(path, "quit\n", { mode: 0o600 });
    }); }, lifetime);
    await configure(page, workspace, mock.profile);
    await start(page, "Read message.txt then finish", false);
    const started = await observed(native, "cycle.started");
    await expect.poll(() => waiting).toBe(true);
    const windowClosed = page.waitForEvent("close");
    await app.evaluate(({ BrowserWindow }) => { BrowserWindow.getAllWindows()[0]!.close(); });
    await windowClosed;
    expect(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length)).toBe(0);
    release();
    await expect.poll(() => readFile(lifetime, "utf8").catch(() => ""), { timeout: 12_000 }).toBe("quit\n");
    await app.close();
    closed = true;
    const history = JSON.parse(await readFile(join(userData, "sessions", "desktop-closed-cycles.json"), "utf8")) as Frame[];
    expect(history).toHaveLength(1);
    expect(history[0]).toMatchObject({ cycle: started.cycle, generation: started.generation, session: started.session,
      summary: "Completed with no window", limitations: "Synthetic integration check was not run", partial: true, stop_reason: "finish" });
    // Relaunch after complete host exit: inspect the saved receipt, never Resume or start again.
    native = await launch(root, workspace, mock.profile);
    closed = false;
    await expect(native.page.getByText("Completed with no window", { exact: true })).toBeVisible();
    await expect(native.page.getByRole("region", { name: "Run receipt" })).toContainText("Synthetic integration check was not run");
    expect(mock.calls).toEqual(["read", "finish"]);
    expect(mock.problems).toEqual([]);
  } finally {
    release();
    try { if (native && !closed) await native.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P017: explicit Quit still stops a waiting task instead of keeping a windowless host", async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "window-quit-"));
  const workspace = join(root, "explicit-quit");
  const mock = await localModel([question("Wait for owner before finishing")]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    native = await launch(root, workspace, mock.profile);
    await configure(native.page, workspace, mock.profile);
    await start(native.page, pauseGoal, false, "read_only");
    const asked = await observed(native, "question");
    await native.app.close();
    const checkpoint = JSON.parse(await readFile(join(native.userData, "sessions", String(asked.session), "checkpoint.json"), "utf8"));
    expect(checkpoint).toMatchObject({ clean_close: true, finished: false });
    expect(mock.calls).toEqual(["ask_user"]);
    expect(mock.problems).toEqual([]);
    native = undefined;
  } finally {
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P018: another project answers through the composer before the first executor is released", async () => {
  test.setTimeout(70_000);
  const root = await mkdtemp(join(await realpath(tmpdir()), "chief-ready-"));
  const first = join(root, "long-project"), second = join(root, "urgent-project");
  let release!: () => void;
  let waiting = false;
  let released = false;
  const gate = new Promise<void>(done => { release = () => { released = true; done(); }; });
  const blockedRead: Reply = { action: "read", params: { path: "message.txt" }, beforeSend: async () => { waiting = true; await gate; } };
  const mock = await localModel([
    { action: "read", params: { path: "message.txt" }, expects: "LONG-PROJECT" }, blockedRead,
    { action: "read", params: { path: "message.txt" }, expects: "URGENT-PROJECT" },
    finish("Urgent project answered before the long worker", ["message.txt"]),
    finish("Long project finished after release"),
  ]);
  let native: NativeSession | undefined;
  const before = new Map([[first, "long-project-only marker\n"], [second, "urgent-project-only marker\n"]]);
  try {
    for (const [folder, content] of before) { await mkdir(folder); await writeFile(join(folder, "message.txt"), content); }
    native = await launch(root, first, mock.profile, second);
    const { page } = native;
    await configure(page, first, mock.profile);
    await start(page, "LONG-PROJECT read message.txt; inspect only and then finish", false);
    const long = await observed(native, "cycle.started");
    await expect.poll(() => waiting).toBe(true);
    const checkpoint = join(native.userData, "sessions", String(long.session), "checkpoint.json");
    const saved = await readFile(checkpoint);
    const begin = performance.now();
    await chooseWorkspace(page, second);
    await start(page, "URGENT-PROJECT read message.txt; answer using only this project", false);
    const urgent = await observed(native, "finished", e => e.cycle !== long.cycle);
    const answeredMs = performance.now() - begin;
    expect(released, "the second project must answer before release of the first executor").toBe(false);
    expect(urgent).toMatchObject({ partial: false, stop_reason: "finish", summary: "Urgent project answered before the long worker" });
    expect(urgent.cycle).not.toBe(long.cycle);
    expect(urgent.session).not.toBe(long.session);
    expect(await readFile(checkpoint)).toEqual(saved);
    await expect(page.getByText("Urgent project answered before the long worker", { exact: true })).toBeVisible();
    await expect(page.getByRole("region", { name: "Run receipt" })).toContainText("urgent-project");
    const statusRows = await page.evaluate(async () => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const result = await api.rpc({ type: "invoke", op: "cycle.status", params: {} });
      if (!result.ok) throw new Error(result.error.code);
      return (result.data as { frames: Frame[] }).frames[0]!.cycles as Frame[];
    });
    expect(statusRows).toHaveLength(2);
    expect(statusRows.find(row => row.cycle === long.cycle)).toMatchObject({ state: "running", folderName: "long-project" });
    expect(statusRows.find(row => row.cycle === urgent.cycle)).toMatchObject({ state: "completed", folderName: "urgent-project" });
    const events = await native.events();
    expect(events.filter(e => e.event === "cycle.started")).toHaveLength(2);
    expect(events.filter(e => e.event === "finished" && e.cycle === long.cycle)).toHaveLength(0);
    release();
    await observed(native, "finished", e => e.cycle === long.cycle);
    expect(mock.calls).toEqual(["read", "read", "finish", "read", "finish"]);
    expect(mock.problems).toEqual([]);
    for (const [folder, content] of before) expect(await readFile(join(folder, "message.txt"), "utf8")).toBe(content);
    console.log("P018 Desktop before-release answer ms", JSON.stringify({ answeredMs: Math.round(answeredMs), cycles: 2, starts: 2, writes: 0, providerCalls: mock.calls.length }));
  } finally {
    release();
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P019: sequential owner answers stay bound to distinct IDs even when titles match", async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "question-scope-"));
  const workspace = join(root, "question-project");
  const mock = await localModel([
    question("Confirm message.txt wording?"),
    question("Confirm message.txt wording?"),
    finish("Scoped questions completed"),
  ]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    native = await launch(root, workspace, mock.profile);
    const { page } = native;
    await configure(page, workspace, mock.profile);
    await start(page, "Ask the owner twice about message.txt, then finish", false);
    const first = await observed(native, "question");
    const card = ownerQuestion(page);
    const input = card.getByRole("textbox", { name: "Custom answer…" });
    await input.fill("First question owner answer");
    await card.getByRole("button", { name: "Send answer", exact: true }).click();
    const second = await observed(native, "question", e => e.question_id !== first.question_id);
    expect(second.text).toBe(first.text);
    expect(second.session).toBe(first.session);
    await expect(input).toHaveValue("");
    await expect(card.getByRole("button", { name: "Send answer", exact: true })).toBeDisabled();
    expect((await native.events()).filter(e => e.event === "question.answered" && e.question_id === second.question_id)).toHaveLength(0);
    await input.fill("Second question owner answer");
    await card.getByRole("button", { name: "Send answer", exact: true }).click();
    await observed(native, "finished");
    const answered = (await native.events()).filter(e => e.event === "question.answered");
    expect(answered.map(e => [e.question_id, e.answer])).toEqual([
      [first.question_id, "First question owner answer"],
      [second.question_id, "Second question owner answer"],
    ]);
    expect(mock.calls).toEqual(["ask_user", "ask_user", "finish"]);
    expect(mock.problems).toEqual([]);
    expect(await readFile(join(workspace, "message.txt"), "utf8")).toBe(initial);
  } finally {
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P019: identical filenames, questions and permissions remain in their selected project", async () => {
  test.setTimeout(75_000);
  const root = await mkdtemp(join(await realpath(tmpdir()), "project-scope-"));
  const a = join(root, "scope-a"), b = join(root, "scope-b");
  const answerA = "Use only scope-a wording", answerB = "Use only scope-b wording";
  const contentA = "scope-a edited once\n", contentB = "scope-b edited once\n";
  const mock = await localModel([
    { action: "read", params: { path: "message.txt" }, expects: "SCOPE-A" },
    { ...question("Confirm message.txt wording?"), expects: "scope-a input" },
    { action: "read", params: { path: "message.txt" }, expects: "SCOPE-B" },
    { ...question("Confirm message.txt wording?"), expects: "scope-b input" },
    { action: "write", params: { path: "message.txt", content: contentB }, expects: answerB },
    finish("Scope B completed"),
    { action: "write", params: { path: "message.txt", content: contentA }, expects: answerA },
    finish("Scope A completed"),
  ]);
  let native: NativeSession | undefined;
  try {
    for (const [folder, content] of [[a, "scope-a input\n"], [b, "scope-b input\n"]]) {
      await mkdir(folder!); await writeFile(join(folder!, "message.txt"), content!);
    }
    native = await launch(root, a, mock.profile, b);
    const { page } = native;
    await configure(page, a, mock.profile);
    const projects = page.getByRole("region", { name: "Projects", exact: true });
    const draft = page.getByRole("textbox", { name: "Message", exact: true });
    await draft.fill("Unsent draft for scope-a only");
    await chooseWorkspace(page, b);
    await expect(draft).toHaveValue("");
    await draft.fill("Unsent draft for scope-b only");
    await projects.getByRole("button", { name: "scope-a", exact: true }).click();
    await expect(draft).toHaveValue("Unsent draft for scope-a only");
    await expect(page.locator('.hc-folder[title="scope-a"]')).toBeVisible();
    await start(page, "SCOPE-A read message.txt, ask the owner, edit only this file", false);
    const qa = await observed(native, "question");
    await projects.getByRole("button", { name: "scope-b", exact: true }).click();
    await expect(draft).toHaveValue("Unsent draft for scope-b only");
    await expect(page.locator('.hc-folder[title="scope-b"]')).toBeVisible();
    await start(page, "SCOPE-B read message.txt, ask the owner, edit only this file", false);
    const qb = await observed(native, "question", e => e.cycle !== qa.cycle);
    expect(qa.question_id).not.toBe(qb.question_id);
    expect(qa.session).not.toBe(qb.session);
    const rows = await page.evaluate(async () => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const reply = await api.rpc({ type: "invoke", op: "cycle.status", params: {} });
      if (!reply.ok) throw new Error(reply.error.code);
      return (reply.data as { frames: Frame[] }).frames[0]!.cycles as Frame[];
    });
    const rowA = rows.find(row => row.cycle === qa.cycle)!, rowB = rows.find(row => row.cycle === qb.cycle)!;
    const checkpointA = join(native.userData, "sessions", String(qa.session), "checkpoint.json");
    const beforeA = await readFile(checkpointA);
    const foreign = (op: "cycle.answer" | "cycle.permission", folderId: unknown, params: Frame) => page.evaluate(async ({ op, folderId, params }) => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const result = await api.rpc({ type: "invoke", op, folderId: String(folderId), params });
      return result.ok ? "accepted" : result.error.code;
    }, { op, folderId, params });
    expect(await foreign("cycle.answer", rowB.folderId, { cycle: qa.cycle, questionId: qa.question_id, text: "foreign answer" })).toBe("unknown_folder");
    expect(await foreign("cycle.answer", rowB.folderId, { cycle: qb.cycle, questionId: qa.question_id, text: "foreign answer" })).not.toBe("accepted");
    expect(await readFile(checkpointA)).toEqual(beforeA);
    await ownerQuestion(page).getByRole("textbox", { name: "Custom answer…" }).fill(answerB);
    await ownerQuestion(page).getByRole("button", { name: "Send answer", exact: true }).click();
    const pb = await observed(native, "permission.request", e => e.cycle === qb.cycle);
    await expect(permission(page)).toContainText("message.txt");
    expect(await foreign("cycle.permission", rowA.folderId, { cycle: qa.cycle, permissionId: pb.permission_id, decision: "allow_once" })).not.toBe("accepted");
    expect(await foreign("cycle.permission", rowA.folderId, { cycle: qb.cycle, permissionId: pb.permission_id, decision: "allow_once" })).toBe("unknown_folder");
    expect(await readFile(join(b, "message.txt"), "utf8")).toBe("scope-b input\n");
    await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
    await observed(native, "finished", e => e.cycle === qb.cycle);
    expect(await readFile(join(b, "message.txt"), "utf8")).toBe(contentB);
    expect(await readFile(join(a, "message.txt"), "utf8")).toBe("scope-a input\n");
    expect(await readFile(checkpointA)).toEqual(beforeA);
    await expect(page.getByRole("region", { name: "Run receipt" })).toContainText("scope-b");
    await page.getByRole("region", { name: "Projects", exact: true }).getByRole("button", { name: "scope-a", exact: true }).click();
    await expect(ownerQuestion(page)).toContainText("Confirm message.txt wording?");
    await expect(ownerQuestion(page).getByRole("textbox", { name: "Custom answer…" })).toHaveValue("");
    await ownerQuestion(page).getByRole("textbox", { name: "Custom answer…" }).fill(answerA);
    await ownerQuestion(page).getByRole("button", { name: "Send answer", exact: true }).click();
    await expect(permission(page)).toContainText("message.txt");
    await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
    await observed(native, "finished", e => e.cycle === qa.cycle);
    expect(await readFile(join(a, "message.txt"), "utf8")).toBe(contentA);
    expect(await readFile(join(b, "message.txt"), "utf8")).toBe(contentB);
    await expect(page.getByRole("region", { name: "Run receipt" })).toContainText("scope-a");
    const events = await native.events();
    expect(events.filter(e => e.event === "cycle.started")).toHaveLength(2);
    expect(events.filter(e => e.event === "question.answered").map(e => [e.cycle, e.answer])).toEqual([[qb.cycle, answerB], [qa.cycle, answerA]]);
    expect(events.filter(e => e.event === "permission.resolved" && e.decision === "allow_once")).toHaveLength(2);
    for (const item of [qa, qb]) {
      const journal = (await readFile(join(native.userData, "sessions", String(item.session), "session.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line) as Frame);
      expect(journal.filter(row => row.kind === "tool_intent" && row.status === "completed" && row.tool === "intent:write")).toHaveLength(1);
    }
    expect(mock.calls).toEqual(["read", "ask_user", "read", "ask_user", "write", "finish", "write", "finish"]);
    expect(mock.problems).toEqual([]);
    console.log("P019 project scope", JSON.stringify({ projects: 2, starts: 2, answeredQuestions: 2, approvedWrites: 2, rejectedForeignDecisions: 4 }));
  } finally {
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P020: one inbox shows three tasks and a second window cannot apply a stale answer", async () => {
  test.setTimeout(80_000);
  const root = await mkdtemp(join(await realpath(tmpdir()), "task-inbox-"));
  const a = join(root, "inbox-alpha"), b = join(root, "inbox-beta"), c = join(root, "inbox-gamma");
  let releaseWorkers!: () => void, releaseFinal!: () => void;
  const workerGate = new Promise<void>(done => { releaseWorkers = done; });
  const finalGate = new Promise<void>(done => { releaseFinal = done; });
  let waiting = 0;
  const afterQuestion = finish("Alpha accepted one owner answer");
  afterQuestion.beforeSend = () => finalGate;
  const beta = finish("Beta completed receipt");
  beta.beforeSend = async () => { waiting++; await workerGate; };
  const gamma = finish("Gamma incomplete receipt");
  gamma.params.partial = true;
  gamma.params.limitations = "Synthetic integration check not run";
  gamma.beforeSend = async () => { waiting++; await workerGate; };
  const mock = await localModel([question("Which alpha branch?"), beta, gamma, afterQuestion]);
  let native: NativeSession | undefined;
  try {
    for (const folder of [a, b, c]) { await mkdir(folder); await writeFile(join(folder, "message.txt"), `${basename(folder)}\n`); }
    native = await launch(root, a, mock.profile, [b, c]);
    const { app, page } = native;
    await configure(page, a, mock.profile);
    await start(page, "Alpha asks for one owner decision", false);
    const asked = await observed(native, "question");
    await chooseWorkspace(page, b);
    await start(page, "Beta finishes independently", false);
    await chooseWorkspace(page, c);
    await start(page, "Gamma reports an incomplete check independently", false);
    await expect.poll(() => waiting).toBe(2);
    const started = (await native.events()).filter(row => row.event === "cycle.started");
    expect(started).toHaveLength(3);
    releaseWorkers();
    await expect.poll(async () => (await native!.events()).filter(row => row.event === "finished").length).toBe(2);
    await openCycleDetails(page);
    const inbox = page.getByRole("complementary", { name: "Active cycles across folders" });
    await expect(inbox.locator('li[data-cycle]')).toHaveCount(3);
    await expect(inbox.getByRole("region", { name: /^Task receipt:/ })).toHaveCount(2);
    await expect(inbox).toContainText("Which alpha branch?");
    await expect(inbox).toContainText("Beta completed receipt");
    await expect(inbox).toContainText("Gamma incomplete receipt");
    await expect(inbox).toContainText("Synthetic integration check not run");
    await inbox.getByRole("button", { name: "Open decision", exact: true }).click();
    await expect(ownerQuestion(page)).toContainText("Which alpha branch?");
    await expect(page.getByRole("region", { name: "Projects", exact: true }).getByRole("button", { name: "inbox-alpha", exact: true })).toHaveAttribute("aria-pressed", "true");
    const otherWindow = app.waitForEvent("window");
    await app.evaluate(({ Menu }) => {
      const item = Menu.getApplicationMenu()?.items.flatMap(entry => entry.submenu?.items ?? []).find(entry => entry.label === "New window");
      if (!item || item.accelerator !== "CmdOrCtrl+Shift+N") throw new Error("New window menu command unavailable");
      item.click();
    });
    const second = await otherWindow;
    await second.waitForLoadState("domcontentloaded");
    await expect(ownerQuestion(second)).toContainText("Which alpha branch?");
    const target = await second.evaluate(async (cycle) => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const reply = await api.rpc({ type: "invoke", op: "cycle.status", params: { cycle } });
      if (!reply.ok) throw new Error(reply.error.code);
      return (reply.data as { frames: Frame[] }).frames[0]!;
    }, asked.cycle);
    await ownerQuestion(second).getByRole("textbox", { name: "Custom answer…" }).fill("Accepted from second window");
    await ownerQuestion(second).getByRole("button", { name: "Send answer", exact: true }).click();
    await expect.poll(async () => (await native!.events()).filter(row => row.event === "question.answered").length).toBe(1);
    const stale = await page.evaluate(async ({ cycle, questionId, folderId }) => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const result = await api.rpc({ type: "invoke", op: "cycle.answer", folderId: String(folderId), params: { cycle, questionId, text: "Late stale answer" } });
      return result.ok ? "accepted" : result.error.code;
    }, { cycle: asked.cycle, questionId: asked.question_id, folderId: target.folderId });
    expect(stale).toBe("question_already_answered");
    releaseFinal();
    await observed(native, "finished", row => row.cycle === asked.cycle);
    await openCycleDetails(second);
    const secondInbox = second.getByRole("complementary", { name: "Active cycles across folders" });
    await expect(secondInbox.locator('li[data-cycle]')).toHaveCount(3);
    await expect(secondInbox.getByRole("region", { name: /^Task receipt:/ })).toHaveCount(3);
    const beforeIds = await secondInbox.locator('li[data-cycle]').evaluateAll(rows => rows.map(row => row.getAttribute("data-cycle")));
    await second.reload();
    await openCycleDetails(second);
    const restoredInbox = second.getByRole("complementary", { name: "Active cycles across folders" });
    await expect(restoredInbox.getByRole("region", { name: /^Task receipt:/ })).toHaveCount(3);
    expect(await restoredInbox.locator('li[data-cycle]').evaluateAll(rows => rows.map(row => row.getAttribute("data-cycle")))).toEqual(beforeIds);
    const journal = (await readFile(join(native.userData, "sessions", String(asked.session), "questions.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line) as Frame);
    expect(journal.filter(row => row.kind === "answer")).toHaveLength(1);
    const events = await native.events();
    expect(events.filter(row => row.event === "cycle.started")).toHaveLength(3);
    expect(events.filter(row => row.event === "question.answered")).toHaveLength(1);
    expect(events.filter(row => row.event === "finished")).toHaveLength(3);
    expect(mock.calls).toEqual(["ask_user", "finish", "finish", "finish"]);
    expect(mock.problems).toEqual([]);
    await page.getByRole("textbox", { name: "Message", exact: true }).fill("Keep the first window draft on Stay");
    await second.getByRole("textbox", { name: "Message", exact: true }).fill("Leave the second window draft");
    await app.evaluate(({ dialog }) => {
      const choices = ["Leave", "Stay"];
      dialog.showMessageBoxSync = ((...args: unknown[]) => {
        const options = args.at(-1) as { buttons?: string[]; cancelId?: number };
        const at = options.buttons?.indexOf(choices.shift() ?? "Stay") ?? -1;
        return at < 0 ? options.cancelId ?? 0 : at;
      }) as typeof dialog.showMessageBoxSync;
    });
    const secondClosed = second.waitForEvent("close");
    await app.evaluate(({ app: main }) => { main.quit(); });
    await secondClosed;
    await expect(page.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Keep the first window draft on Stay");
    expect(await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().length)).toBe(1);
    const stillOpen = await page.evaluate(async () => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      return (await api.rpc({ type: "folder.list" })).ok;
    });
    expect(stillOpen).toBe(true);
    await page.getByRole("textbox", { name: "Message", exact: true }).fill("");
    console.log("P020 inbox evidence", JSON.stringify({ tasks: 3, beforeAnswerQuestions: 1, beforeAnswerReceipts: 2, finalReceipts: 3, answerRows: 1, starts: 3, secondWindow: true, replayedFinals: 0, multiwindowStayKeepsBridge: true }));
  } finally {
    releaseWorkers(); releaseFinal();
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P020: finishing an RPC from a closed window never quits its live sibling", async () => {
  test.setTimeout(45_000);
  const root = await mkdtemp(join(await realpath(tmpdir()), "window-rpc-"));
  const workspace = join(root, "rpc-project");
  const originalCli = process.env.SQWIDIX_CLI;
  if (!originalCli) throw new Error("An installed CLI is required for the native fixture");
  const wrapper = join(root, "delayed-sqwidix");
  const ready = join(root, "rpc-ready"), release = join(root, "rpc-release"), finished = join(root, "rpc-finished");
  const quits = join(root, "unexpected-quits");
  await writeFile(wrapper, `#!${join(dirname(originalCli), "python")} -I\nimport os, subprocess, sys, time\nfrom pathlib import Path\nif sys.argv[1:3] == ["presets", "list"]:\n    Path(${JSON.stringify(ready)}).write_text("ready")\n    deadline = time.monotonic() + 15\n    while not Path(${JSON.stringify(release)}).exists() and time.monotonic() < deadline:\n        time.sleep(0.02)\n    result = subprocess.run([${JSON.stringify(originalCli)}, *sys.argv[1:]])\n    Path(${JSON.stringify(finished)}).write_text("finished")\n    sys.exit(result.returncode)\nos.execv(${JSON.stringify(originalCli)}, [${JSON.stringify(originalCli)}, *sys.argv[1:]])\n`, { mode: 0o700 });
  await chmod(wrapper, 0o700);
  const mock = await localModel([]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    process.env.SQWIDIX_CLI = wrapper;
    try { native = await launch(root, workspace, mock.profile); }
    finally { process.env.SQWIDIX_CLI = originalCli; }
    const { app, page } = native;
    await chooseWorkspace(page, workspace);
    const nextWindow = app.waitForEvent("window");
    await app.evaluate(({ Menu }) => { Menu.getApplicationMenu()!.items[0]!.submenu!.items.find(item => item.label === "New window")!.click(); });
    const sibling = await nextWindow;
    await sibling.waitForLoadState("domcontentloaded");
    await sibling.getByRole("textbox", { name: "Message", exact: true }).fill("Keep this sibling draft");
    await app.evaluate(({ app: main, dialog }, file) => {
      main.on("before-quit", () => { process.getBuiltinModule("fs").appendFileSync(file, "quit\n", { mode: 0o600 }); });
      dialog.showMessageBoxSync = (() => 0) as typeof dialog.showMessageBoxSync;
    }, quits);
    await page.evaluate(() => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      void api.rpc({ type: "invoke", op: "presets.list", params: {} });
    });
    await expect.poll(() => readFile(ready, "utf8").catch(() => "")).toBe("ready");
    const closed = page.waitForEvent("close");
    const win = await app.browserWindow(page);
    await win.evaluate(window => { window.close(); });
    await closed;
    await writeFile(release, "release");
    await expect.poll(() => readFile(finished, "utf8").catch(() => "")).toBe("finished");
    await delay(500);
    expect(await readFile(quits, "utf8").catch(() => "")).toBe("");
    await expect(sibling.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Keep this sibling draft");
    expect(await sibling.evaluate(async () => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      return (await api.rpc({ type: "folder.list" })).ok;
    })).toBe(true);
    await sibling.getByRole("textbox", { name: "Message", exact: true }).fill("");
    expect(mock.calls).toEqual([]);
  } finally {
    process.env.SQWIDIX_CLI = originalCli;
    await writeFile(release, "release");
    try {
      if (native) {
        await native.app.evaluate(({ dialog }) => { dialog.showMessageBoxSync = (() => 1) as typeof dialog.showMessageBoxSync; }).catch(() => {});
        await native.app.close();
      }
    }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P020: live background question does not consume the foreground decision", async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "inbox-background-"));
  const workspace = join(root, "background-project");
  const backgroundText = "Optional background choice";
  const foregroundText = "Blocking foreground choice";
  const mock = await localModel([
    { action: "ask_user", params: { text: backgroundText, background: true } },
    question(foregroundText),
    finish("Both owner decisions applied once"),
  ]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    native = await launch(root, workspace, mock.profile);
    await configure(native.page, workspace, mock.profile);
    await start(native.page, "Ask a background and a foreground choice before finishing", false);
    await observed(native, "question", row => row.text === foregroundText);
    const questions = (await native.events()).filter(row => row.event === "question");
    expect(questions).toHaveLength(2);
    const card = ownerQuestion(native.page);
    await expect(card).toContainText("1/2");
    await expect(card).toContainText(backgroundText);
    await card.getByRole("textbox", { name: "Custom answer…" }).fill("Background accepted");
    await card.getByRole("button", { name: "Send answer", exact: true }).click();
    await expect(card).toContainText(foregroundText);
    await expect(card.getByRole("textbox", { name: "Custom answer…" })).toHaveValue("");
    const afterBackground = await native.page.evaluate(async () => {
      const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
      const reply = await api.rpc({ type: "invoke", op: "cycle.status", params: {} });
      if (!reply.ok) throw new Error(reply.error.code);
      return ((reply.data as { frames: Frame[] }).frames[0]!.cycles as Frame[])[0]!;
    });
    expect(afterBackground.state).toBe("waiting_user");
    await card.getByRole("textbox", { name: "Custom answer…" }).fill("Foreground accepted");
    await card.getByRole("button", { name: "Send answer", exact: true }).click();
    await observed(native, "finished");
    const events = await native.events();
    expect(events.filter(row => row.event === "question.answered")).toHaveLength(2);
    expect(events.filter(row => row.event === "finished")).toHaveLength(1);
    expect(mock.calls).toEqual(["ask_user", "ask_user", "finish"]);
    expect(mock.problems).toEqual([]);
  } finally {
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

for (const kind of ["quota", "stale"] as const) test(`P021: ${kind} resource observation stops the real sidecar before a provider call`, async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "resource-gate-"));
  const workspace = join(root, "resource-project");
  const installedCli = process.env.SQWIDIX_CLI;
  if (!installedCli) throw new Error("Set an absolute installed SQWIDIX_CLI for resource fixtures");
  const wrapper = join(root, "resource-sqwidix");
  await writeFile(wrapper, `#!${join(dirname(installedCli), "python")} -I\nimport errno, os, sys, tempfile\nif sys.argv[1:2] == ["sidecar"]:\n    if ${JSON.stringify(kind)} == "quota":\n        def refuse(*_args, **_kwargs):\n            raise OSError(errno.EDQUOT, "synthetic temporary user quota")\n        tempfile.TemporaryFile = refuse\n    else:\n        from dataclasses import replace\n        from sqwidix import loop\n        measure = loop.measure_resources\n        loop.measure_resources = lambda workspace: replace(measure(workspace), observed_at=0.0)\n    from sqwidix.cli import main\n    raise SystemExit(main(sys.argv[1:]))\nos.execv(${JSON.stringify(installedCli)}, [${JSON.stringify(installedCli)}, *sys.argv[1:]])\n`, { mode: 0o700 });
  const mock = await localModel([]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    process.env.SQWIDIX_CLI = wrapper;
    try { native = await launch(root, workspace, mock.profile); }
    finally { process.env.SQWIDIX_CLI = installedCli; }
    const { page } = native;
    await configure(page, workspace, mock.profile);
    await start(page, "Read message.txt without changing the project", false);
    const done = await observed(native, "finished");
    const expected = kind === "quota" ? "temporary_quota_exceeded" : "resource_observation_stale";
    expect(done).toMatchObject({ partial: true, stop_reason: "error" });
    await expect(page.getByRole("region", { name: "Run receipt" })).toContainText(expected);
    const journal = (await readFile(join(native.userData, "sessions", String(done.session), "session.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line) as Frame);
    const passport = journal.find(row => row.kind === "resource_passport")!.resources as Frame;
    expect(passport.launch_blocker).toBe(expected);
    expect(passport.temp_free_bytes).toBeGreaterThan(0);
    expect(passport.project_write_tested).toBe(false);
    expect(journal.filter(row => row.kind === "tool_intent")).toHaveLength(0);
    expect(mock.calls).toEqual([]);
    expect(mock.problems).toEqual([]);
    expect(await readFile(join(workspace, "message.txt"), "utf8")).toBe(initial);
    console.log("P021 Desktop resource gate", JSON.stringify({ kind, providerCalls: mock.calls.length, blocker: expected, tempFreePositive: Number(passport.temp_free_bytes) > 0 }));
  } finally {
    process.env.SQWIDIX_CLI = installedCli;
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P022: pressure after the provider reply blocks a local child but leaves the real read responsive", async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "headroom-"));
  const workspace = join(root, "headroom-project");
  const installedCli = process.env.SQWIDIX_CLI;
  if (!installedCli) throw new Error("Set an absolute installed SQWIDIX_CLI for headroom fixtures");
  const wrapper = join(root, "headroom-sqwidix");
  const pressure = join(root, "pressure");
  await writeFile(wrapper, `#!${join(dirname(installedCli), "python")} -I\nimport os, sys, time\nif sys.argv[1:2] == ["sidecar"]:\n    from dataclasses import replace\n    from pathlib import Path\n    from sqwidix import loop, verification\n    from sqwidix.resource_passport import measure_resources\n    def observe(workspace):\n        ram = 16 if Path(${JSON.stringify(pressure)}).exists() else 8192\n        return replace(measure_resources(workspace), observed_at=time.time(), cpu_count=8, load1=0.0, ram_total_bytes=16384*1024*1024, ram_available_bytes=ram*1024*1024)\n    loop.measure_resources = verification.measure_resources = observe\n    from sqwidix.cli import main\n    raise SystemExit(main(sys.argv[1:]))\nos.execv(${JSON.stringify(installedCli)}, [${JSON.stringify(installedCli)}, *sys.argv[1:]])\n`, { mode: 0o700 });
  const mock = await localModel([
    { action: "spawn", params: { role: "researcher", goal: "Inspect the fixture", target: "local" }, beforeSend: async () => { await writeFile(pressure, "synthetic low memory"); } },
    { action: "read", params: { path: "message.txt" }, expects: "Действие не запущено" },
    { ...finish("Only the light read was performed"), expects: initial.trim() },
  ]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    process.env.SQWIDIX_CLI = wrapper;
    try { native = await launch(root, workspace, mock.profile); }
    finally { process.env.SQWIDIX_CLI = installedCli; }
    await configure(native.page, workspace, mock.profile);
    await start(native.page, "Ask a local researcher if resources allow, then read message.txt", false);
    await observed(native, "permission.request");
    await openCycleDetails(native.page);
    await permission(native.page).getByRole("button", { name: "Allow", exact: true }).click();
    const done = await observed(native, "finished");
    expect(done).toMatchObject({ partial: true, stop_reason: "finish" });
    await expect(native.page.getByRole("region", { name: "Run receipt" })).toContainText("resource_ram_headroom");
    const journal = (await readFile(join(native.userData, "sessions", String(done.session), "session.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line) as Frame);
    const startup = journal.find(row => row.kind === "resource_passport")!.resources as Frame;
    const admission = journal.find(row => row.kind === "resource_admission")!;
    expect(startup.ram_available_bytes).toBe(8192 * 1024 * 1024);
    expect(admission).toMatchObject({ action: "spawn", profile: "child", granted: false, reason: "resource_ram_headroom" });
    expect((admission.resources as Frame).ram_available_bytes).toBe(16 * 1024 * 1024);
    expect(journal.filter(row => row.kind === "tool_intent")).toHaveLength(0);
    expect(mock.calls).toEqual(["spawn", "read", "finish"]);
    expect((await native.events()).filter(row => row.event === "child_spawned")).toHaveLength(0);
    expect(mock.problems).toEqual([]);
    expect(await readFile(join(workspace, "message.txt"), "utf8")).toBe(initial);
    console.log("P022 Desktop headroom", JSON.stringify({ startupMiB: 8192, actionMiB: 16, heavyGranted: admission.granted, lightReadObserved: true, providerPosts: mock.calls.length, partial: done.partial }));
  } finally {
    process.env.SQWIDIX_CLI = installedCli;
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P023: a resource-held child survives checkpoint Resume and starts once after stable recovery", async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "recovery-"));
  const workspace = join(root, "recovery-project");
  const installedCli = process.env.SQWIDIX_CLI;
  if (!installedCli) throw new Error("Set an absolute installed SQWIDIX_CLI for recovery fixtures");
  const wrapper = join(root, "recovery-sqwidix");
  const metrics = join(root, "metrics.json");
  const epoch = Date.now() / 1000;
  const observeAt = (offset: number, ram: number) => writeFile(metrics, JSON.stringify({ at: epoch + offset, ram }));
  await observeAt(0, 8192);
  await writeFile(wrapper, `#!${join(dirname(installedCli), "python")} -I\nimport json, os, sys, time\nif sys.argv[1:2] == ["sidecar"]:\n    from dataclasses import replace\n    from pathlib import Path\n    from sqwidix import loop\n    from sqwidix.resource_passport import measure_resources\n    def metric():\n        return json.loads(Path(${JSON.stringify(metrics)}).read_text())\n    class Clock:\n        def time(self):\n            return metric()["at"]\n        def __getattr__(self, name):\n            return getattr(time, name)\n    def observe(workspace):\n        row = metric()\n        return replace(measure_resources(workspace), observed_at=row["at"], cpu_count=8, load1=0.0, ram_total_bytes=16384*1024*1024, ram_available_bytes=row["ram"]*1024*1024)\n    loop.time = Clock()\n    loop.measure_resources = observe\n    from sqwidix.cli import main\n    raise SystemExit(main(sys.argv[1:]))\nos.execv(${JSON.stringify(installedCli)}, [${JSON.stringify(installedCli)}, *sys.argv[1:]])\n`, { mode: 0o700 });
  const mock = await localModel([
    { action: "spawn", params: { role: "researcher", goal: "Inspect the held fixture", task_id: "held-fixture" } },
    { action: "wait_children", params: {}, beforeSend: () => observeAt(1, 16) },
    { action: "read", params: { path: "message.txt" }, expects: "resource_wait" },
    { ...finish("Only the light read was completed; the child remains queued"), expects: initial.trim() },
    { action: "wait_children", params: {}, beforeSend: () => observeAt(100, 8192) },
    { action: "wait_children", params: {}, beforeSend: () => observeAt(105, 8192), expects: "resource_wait" },
    finish("Held fixture inspected"),
    finish("Held child receipt collected"),
  ]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    process.env.SQWIDIX_CLI = wrapper;
    try { native = await launch(root, workspace, mock.profile); }
    finally { process.env.SQWIDIX_CLI = installedCli; }
    const { page } = native;
    await configure(page, workspace, mock.profile);
    await start(page, "Ask a local researcher to inspect the fixture; keep queued work if resources are unavailable", false);
    await observed(native, "permission.request");
    await openCycleDetails(page);
    await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
    const paused = await observed(native, "finished");
    expect(paused).toMatchObject({ partial: true, stop_reason: "waiting_resources" });
    await expect(status(page)).toContainText("Waiting for resources");
    const checkpointPath = join(native.userData, "sessions", String(paused.session), "checkpoint.json");
    const checkpoint = JSON.parse(await readFile(checkpointPath, "utf8")) as Frame;
    expect(checkpoint.finished).toBe(false);
    expect((checkpoint.resource_governor as Frame).slots).toBe(0);
    const queue = (checkpoint.children as Frame).queue as unknown[][];
    expect(queue).toHaveLength(1);
    expect((await native.events()).filter(row => row.event === "child_spawned")).toHaveLength(0);
    await status(page).getByRole("button", { name: "Resume", exact: true }).click();
    const resumed = await observed(native, "cycle.resumed");
    const done = await observed(native, "finished", row => row.seq !== paused.seq);
    expect(done).toMatchObject({ partial: false, stop_reason: "finish", cycle: paused.cycle, session: paused.session });
    expect(resumed.session).toBe(paused.session);
    const events = await native.events();
    const starts = events.filter(row => row.event === "child_spawned");
    const finalCheckpoint = JSON.parse(await readFile(checkpointPath, "utf8")) as Frame;
    const journal = (await readFile(join(dirname(checkpointPath), "session.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line) as Frame);
    expect(starts).toHaveLength(1);
    const engineStarts = journal.filter(row => row.kind === "agent_started" && row.agent === queue[0]![0]);
    expect(engineStarts).toHaveLength(1);
    expect(starts[0]!.child_id).toBe(queue[0]![0]);
    expect(events.filter(row => row.event === "cycle.started")).toHaveLength(1);
    expect(events.filter(row => row.event === "cycle.resumed")).toHaveLength(1);
    expect((finalCheckpoint.children as Frame).queue).toEqual([]);
    expect(mock.calls).toEqual(["spawn", "wait_children", "read", "finish", "wait_children", "wait_children", "finish", "finish"]);
    expect(mock.problems).toEqual([]);
    expect(await readFile(join(workspace, "message.txt"), "utf8")).toBe(initial);
    console.log("P023 Desktop recovery", JSON.stringify({ beforePressure: 8192, pressure: 16, heldChild: queue[0]![0], sameSession: done.session === paused.session, childStarts: starts.length, resumeCount: 1, providerPosts: mock.calls.length }));
  } finally {
    process.env.SQWIDIX_CLI = installedCli;
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

for (const denied of [false, true]) test(`P024: optional light endpoint ${denied ? "returns a named refusal to main" : "handles the read without replacing main"}`, async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "model-routes-"));
  const workspace = join(root, "routes-project");
  const installedCli = process.env.SQWIDIX_CLI;
  if (!installedCli) throw new Error("Set an absolute installed SQWIDIX_CLI for model-route fixtures");
  const light = await localModel(denied ? [] : [
    { action: "read", params: { path: "message.txt" } },
    { ...finish("Light route read the fixture"), expects: initial.trim() },
  ], denied);
  const main = await localModel([
    { action: "spawn", params: { role: "researcher", goal: "Locate message.txt", task_id: "light-reader" } },
    { action: "wait_children", params: {} },
    ...(denied ? [{ action: "read", params: { path: "message.txt" }, expects: "return_to_main" } as Reply] : []),
    { ...finish("Main route collected the observed fixture result"), expects: denied ? initial.trim() : "Light route read the fixture" },
  ]);
  const keyFile = join(root, "fixture-light-key.txt");
  await writeFile(keyFile, `SQWIDIX_API_KEY=${light.fakeKey}\n`, { mode: 0o600 });
  const wrapper = join(root, "routes-sqwidix");
  await writeFile(wrapper, `#!${join(dirname(installedCli), "python")} -I\nimport os, sys\nfrom pathlib import Path\nif sys.argv[1:2] == ["sidecar"]:\n    args = sys.argv[1:]\n    index = args.index("--config") + 1\n    original = Path(args[index])\n    configured = original.with_name(original.stem + "-fixture-mini.toml")\n    configured.write_text(original.read_text() + ${JSON.stringify(`\n[model.mini]\nbase_url = ${JSON.stringify(light.profile.baseUrl)}\nmodel = ${JSON.stringify(light.profile.model)}\nkey_file = ${JSON.stringify(keyFile)}\ntimeout = 3\n`)})\n    configured.chmod(0o600)\n    args[index] = str(configured)\n    os.execv(${JSON.stringify(installedCli)}, [${JSON.stringify(installedCli)}, *args])\nos.execv(${JSON.stringify(installedCli)}, [${JSON.stringify(installedCli)}, *sys.argv[1:]])\n`, { mode: 0o700 });
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    process.env.SQWIDIX_CLI = wrapper;
    try { native = await launch(root, workspace, main.profile); }
    finally { process.env.SQWIDIX_CLI = installedCli; }
    const { page } = native;
    await configure(page, workspace, main.profile);
    await start(page, "Use one optional short read-only researcher for message.txt", false);
    await observed(native, "permission.request");
    await openCycleDetails(page);
    await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
    const done = await observed(native, "finished");
    expect(done).toMatchObject({ partial: false, stop_reason: "finish" });
    const events = await native.events();
    const child = events.find(row => row.event === "child_spawned")!;
    expect(child.model).toBe(light.profile.model);
    const receipt = events.find(row => row.event === "child_finished" && row.child_id === child.child_id)!;
    expect(receipt.state).toBe(denied ? "partial" : "completed");
    if (denied) expect(String(receipt.summary)).toContain("return_to_main");
    await expect(page.getByRole("list", { name: "Subagents" })).toContainText(denied ? "return_to_main" : "Light route read the fixture");
    const journal = (await readFile(join(native.userData, "sessions", String(done.session), "session.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line) as Frame);
    expect(journal.find(row => row.kind === "model_route" && row.agent === child.child_id)).toMatchObject({ route: "mini", model: light.profile.model, reason: "inexpensive_read_only" });
    expect(main.calls).toEqual(denied ? ["spawn", "wait_children", "read", "finish"] : ["spawn", "wait_children", "finish"]);
    expect(light.calls).toEqual(denied ? ["denied"] : ["read", "finish"]);
    expect(main.problems).toEqual([]);
    expect(light.problems).toEqual([]);
    expect(await readFile(join(workspace, "message.txt"), "utf8")).toBe(initial);
    console.log("P024 Desktop routes", JSON.stringify({ denied, mainPosts: main.calls.length, lightPosts: light.calls.length, sameModelId: main.profile.model === light.profile.model, childState: receipt.state, rootPartial: done.partial }));
  } finally {
    process.env.SQWIDIX_CLI = installedCli;
    try { await native?.app.close(); }
    finally { await main.close(); await light.close(); await rm(root, { recursive: true, force: true }); }
  }
});

for (const solo of [true, false]) test(`P025: ${solo ? "owner solo refuses a child before permission" : "accepted delegation explains its review cost"}`, async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "delegation-"));
  const workspace = join(root, "delegation-project");
  const replies: Reply[] = solo ? [
    { action: "spawn", params: { role: "researcher", goal: "Inspect message.txt", task_id: "fixture-reader" } },
    { action: "read", params: { path: "message.txt" }, expects: "owner_solo" },
    { ...finish("Only the root read was performed"), expects: initial.trim() },
  ] : [
    { action: "spawn", params: { role: "researcher", goal: "Inspect message.txt", task_id: "fixture-reader" } },
    { action: "wait_children", params: {}, expects: "read_only_check" },
    { action: "read", params: { path: "message.txt" } },
    { ...finish("Separate read-only observation completed"), expects: initial.trim() },
    { ...finish("Parent checked the child observation"), expects: "Separate read-only observation completed" },
  ];
  const mock = await localModel(replies);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    native = await launch(root, workspace, mock.profile);
    const { page } = native;
    await configure(page, workspace, mock.profile);
    await start(page, solo ? "Work alone. Read message.txt without helpers" : "Collect a separate read-only observation of message.txt", false);
    if (!solo) {
      await observed(native, "permission.request");
      await openCycleDetails(page);
      await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
    }
    const done = await observed(native, "finished");
    expect(done).toMatchObject({ stop_reason: "finish", partial: false });
    const events = await native.events();
    expect(events.filter(row => row.event === "permission.request")).toHaveLength(solo ? 0 : 1);
    expect(events.filter(row => row.event === "child_spawned")).toHaveLength(solo ? 0 : 1);
    const journal = (await readFile(join(native.userData, "sessions", String(done.session), "session.jsonl"), "utf8")).trim().split("\n").map(line => JSON.parse(line) as Frame);
    const decisions = journal.filter(row => row.kind === "delegation_decision");
    expect(decisions).toHaveLength(1);
    expect(decisions[0]).toMatchObject(solo
      ? { reason: "owner_solo", state: "not_started", integration_cost: "none" }
      : { reason: "read_only_check", state: "accepted_not_started", integration_cost: "parent_review", isolation_verified: false });
    expect(events.filter(row => row.event === "step" && row.action === "delegation_decision")).toHaveLength(1);
    expect(mock.calls).toEqual(solo ? ["spawn", "read", "finish"] : ["spawn", "wait_children", "read", "finish", "finish"]);
    expect(mock.problems).toEqual([]);
    expect(await readFile(join(workspace, "message.txt"), "utf8")).toBe(initial);
    console.log("P025 Desktop delegation", JSON.stringify({ solo, providerPosts: mock.calls.length, childStarts: solo ? 0 : 1, permissionRequests: solo ? 0 : 1, reason: decisions[0]!.reason }));
  } finally {
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P026: child gets the scoped brief and fresh host contract without parent chat", async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "brief-"));
  const workspace = join(root, "brief-project");
  const mock = await localModel([
    { action: "read", params: { path: "parent.txt" } },
    { action: "spawn", params: { role: "researcher", goal: "Inspect message.txt only", task_id: "brief-reader",
      limits: { seconds: 60, steps: 6 }, brief: { objective: "Observe the fixture", files: ["message.txt"],
        done_when: ["Report observed wording"], checks: ["fixture-read"] } } },
    { action: "wait_children", params: {} },
    { action: "read", params: { path: "message.txt" }, expects: "## Контракт ребёнка" },
    { ...finish("BRIEF-CHILD-READY-P026"), expects: initial.trim() },
    { ...finish("Parent checked the scoped child"), expects: "BRIEF-CHILD-READY-P026" },
  ]);
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await writeFile(join(workspace, "message.txt"), initial);
    await writeFile(join(workspace, "parent.txt"), "ROOT-PRIVATE-OBSERVATION-P026\n");
    native = await launch(root, workspace, mock.profile);
    const { page } = native;
    await configure(page, workspace, mock.profile);
    await start(page, "ROOT-PRIVATE-PLAN-P026: read parent.txt then request a scoped observation of message.txt", false);
    await observed(native, "permission.request");
    await openCycleDetails(page);
    await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
    const done = await observed(native, "finished");
    expect(done).toMatchObject({ stop_reason: "finish", partial: false });
    const queries = (await readFile(join(native.userData, "sessions", String(done.session), "queries.jsonl"), "utf8"))
      .trim().split("\n").map(line => JSON.parse(line) as { agent: string; messages: { role: string; content: string }[] });
    const child = queries.filter(row => row.agent === "root.1");
    expect(child).toHaveLength(2);
    for (const row of child) {
      const text = row.messages.map(message => message.content).join("\n");
      expect(text).toContain("files: message.txt");
      expect(text).toContain("checks: fixture-read");
      expect(text).not.toContain("ROOT-PRIVATE-PLAN-P026");
      expect(text).not.toContain("ROOT-PRIVATE-OBSERVATION-P026");
      const block = row.messages.find(message => message.content.includes("## Контракт ребёнка\n"))!;
      const tail = block.content.split("## Контракт ребёнка\n")[1]!.split("\n")[0]!;
      const host = JSON.parse(tail) as { allowed_tools: string[]; remaining_seconds: number; remaining_steps: number; result_format: string };
      expect(host.allowed_tools).toContain("read");
      expect(host.allowed_tools).not.toContain("write");
      expect(host.allowed_tools).not.toContain("spawn");
      expect(host.remaining_seconds).toBeGreaterThan(0);
      expect(host.remaining_seconds).toBeLessThanOrEqual(60);
      expect(host.remaining_steps).toBeGreaterThan(0);
      expect(host.remaining_steps).toBeLessThanOrEqual(6);
      expect(host.result_format).toContain("finish.params");
    }
    expect(child[0]!.messages[0]!.content).toBe(child[1]!.messages[0]!.content);
    expect((await native.events()).filter(row => row.event === "child_spawned")).toHaveLength(1);
    expect(mock.calls).toEqual(["read", "spawn", "wait_children", "read", "finish", "finish"]);
    expect(mock.problems).toEqual([]);
    console.log("P026 Desktop brief", JSON.stringify({ providerPosts: mock.calls.length, childStarts: 1,
      childRequests: child.length, parentChatAbsent: true, effectiveReadOnly: true, freshBudget: true }));
  } finally {
    try { await native?.app.close(); }
    finally { await mock.close(); await rm(root, { recursive: true, force: true }); }
  }
});

test("P001: direct S through Electron and the installed local sidecar", async () => directS());

test("P010: keyboard receipt distinguishes a failed S test from a completed edit", async () => directS(undefined, true));

test("P009: one Send click starts S without waiting for a stalled owner endpoint", async () => {
  const sockets = new Set<Socket>();
  let connections = 0;
  const owner = tcpServer(socket => {
    // Accept but never answer, including the TLS handshake. No credentials are needed.
    connections++;
    sockets.add(socket);
    socket.on("error", () => socket.destroy());
    socket.once("close", () => sockets.delete(socket));
  });
  await new Promise<void>((resolve, reject) => {
    owner.once("error", reject);
    owner.listen(0, "127.0.0.1", resolve);
  });
  try {
    const address = owner.address();
    if (!address || typeof address === "string") throw new Error("Missing loopback owner port");
    await directS(address.port);
    expect(connections).toBe(0);
  } finally {
    for (const socket of sockets) socket.destroy();
    await new Promise<void>(resolve => owner.close(() => resolve()));
  }
});

test("Electron and the real sidecar: revise, approve, answer, edit, rollback, export, diagnose, close and resume", async () => {
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-native-"));
  const workspace = join(root, "native-editor-fixture");
  const pauseWorkspace = join(root, "native-resume-fixture");
  let mock: Awaited<ReturnType<typeof localModel>> | undefined;
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await mkdir(pauseWorkspace);
    const target = join(workspace, file);
    const pauseTarget = join(pauseWorkspace, file);
    await writeFile(target, initial);
    await writeFile(pauseTarget, initial);
    mock = await localModel();
    native = await test.step("Launch sandboxed Electron", () => launch(root, workspace, mock!.profile, pauseWorkspace));
    const page = native.page;
    await test.step("Configure the model and paste its key", () => configure(page, workspace, mock!.profile));
    const keys = await textFiles(join(native.userData, "sessions", "model-credentials"), ".key");
    expect(keys).toHaveLength(1);
    expect((await stat(keys[0]!)).mode & 0o777).toBe(0o600);
    expect(mock.hasProbe()).toBe(true);
    await start(page, editGoal, true);
    const first = await observed(native, "plan.ready");
    await expect(preEdit(page)).toContainText("Fixture initial plan");
    expect(await readFile(target, "utf8")).toBe(initial);
    await preEdit(page).getByRole("textbox", { name: /revise the plan/i }).fill(revision);
    await preEdit(page).getByRole("button", { name: "Revise plan", exact: true }).click();
    await observed(native, "plan.approved", e => e.plan_id === first.plan_id && e.decision === "revise");
    const revised = await observed(native, "plan.ready", e => e.cycle === first.cycle && e.plan_id !== first.plan_id);
    await expect(preEdit(page)).toContainText("Fixture revised plan");
    expect(await readFile(target, "utf8")).toBe(initial);
    await preEdit(page).getByRole("button", { name: "Approve", exact: true }).click();
    await observed(native, "plan.approved", e => e.plan_id === revised.plan_id && e.decision === "approve");

    const asked = await observed(native, "question", e => e.cycle === first.cycle);
    await expect(ownerQuestion(page)).toContainText("Which fixture wording should be used?");
    expect(await readFile(target, "utf8")).toBe(initial);
    await ownerQuestion(page).getByRole("textbox", { name: /Custom answer/i }).fill(answer);
    await ownerQuestion(page).getByRole("button", { name: "Send answer", exact: true }).click();
    await observed(native, "question.answered", e => e.question_id === asked.question_id && e.by === "owner");
    await expect(ownerQuestion(page)).toHaveCount(0);

    const request = await observed(native, "permission.request", e => e.cycle === first.cycle);
    await expect(permission(page)).toContainText(file);
    expect(await readFile(target, "utf8")).toBe(initial);
    await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
    await observed(native, "permission.resolved", e => e.permission_id === request.permission_id && e.decision === "allow_once");
    await expect.poll(() => readFile(target, "utf8")).toBe(firstWrite);
    for (const expected of [interim, updated]) {
      await expect(permission(page)).toBeVisible();
      await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
      await expect.poll(() => readFile(target, "utf8")).toBe(expected);
    }
    const finished = await observed(native, "finished", e => e.cycle === first.cycle);
    expect(finished.partial === false && finished.stop_reason === "finish").toBe(true);
    await openCycleDetails(page);
    await expect(status(page).getByRole("heading", { name: "Cycle completed" })).toBeVisible();
    expect(await readFile(target, "utf8")).toBe(updated);
    expect(mock.calls).toEqual(["plan_write", "plan_write", "ask_user", "write", "write", "write", "finish"]);
    await verifyArtifacts(native, target, first.cycle, mock.fakeKey);

    // Rollback is terminal-only. An independent bound workspace leaves one
    // unambiguous run in its restored history for the active-close scenario.
    await chooseWorkspace(page, pauseWorkspace);
    mock.replies.push(question("Is the fixture ready to resume?"));
    await start(page, pauseGoal, false);
    const paused = await observed(native, "question", e => e.cycle !== first.cycle);
    await expect(ownerQuestion(page)).toContainText("Is the fixture ready to resume?");
    await closePausedCycle(native, paused);
    native = undefined;
    expect(await readFile(pauseTarget, "utf8")).toBe(initial);

    mock.replies.push(finish("Fixture resumed and completed"));
    native = await launch(root, pauseWorkspace, mock.profile);
    await resumePausedCycle(native, pauseWorkspace, paused);
    await verifyFallbackAndChildren(native, mock, paused.cycle);
    expect(mock.problems).toEqual([]);
    expect(mock.replies).toHaveLength(0);
    expect(await readFile(target, "utf8")).toBe(interim);
    expect(await readFile(pauseTarget, "utf8")).toBe(initial);
  } finally {
    try { await native?.app.close(); }
    finally {
      try { await mock?.close(); }
      finally { await rm(root, { recursive: true, force: true }); }
    }
  }
});

function liveProfile(): Profile {
  const config = process.env.HARNESS_LIVE_CONFIG;
  if (!config) throw new Error("Live UI requires an external TOML path in HARNESS_LIVE_CONFIG");
  const python = process.env.HARNESS_E2E_PYTHON ?? "python3";
  // Python stdlib TOML; stdout carries connection settings only, never credential values.
  const source = `
import json, stat, sys, tomllib
from pathlib import Path
p = Path(sys.argv[1]).expanduser().resolve(strict=True)
checkout = Path(sys.argv[2]).resolve()
assert not p.is_relative_to(checkout)
with p.open('rb') as fh:
    m = tomllib.load(fh)['model']
url, model = m['base_url'].rstrip('/'), m['model'].strip()
assert url == 'https://api.zakapi.tech/v1' and model
key = (p.parent / Path(m['key_file']).expanduser()).resolve(strict=True)
assert not key.is_relative_to(checkout) and key.is_file() and stat.S_IMODE(key.stat().st_mode) == 0o600
assert any(k.strip() in {'HARNESS_API_KEY', 'SQWIDIX_API_KEY'} and v.strip().strip(chr(34) + chr(39))
           for line in key.read_text().splitlines() for k, eq, v in [line.partition('=')] if eq)
print(json.dumps({'baseUrl': url, 'model': model, 'keyFile': str(key)}))`;
  try {
    return JSON.parse(execFileSync(python, ["-I", "-c", source, config, resolve(appDir, "..")], {
      encoding: "utf8", timeout: 4000, stdio: ["ignore", "pipe", "ignore"],
    })) as Profile;
  } catch {
    throw new Error("Invalid live provider config: expected the approved HTTPS endpoint and external mode-0600 key_file");
  }
}

async function statusModel(statusCode: number, errorCode?: string) {
  const fakeKey = `fixture-model-${randomUUID()}`;
  const model = "native-status-model";
  let chatCalls = 0;
  const server = createServer((req, res) => {
    if (req.method === "GET" && req.url === "/v1/models") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ object: "list", data: [{ id: model, object: "model" }] }));
      return;
    }
    if (req.method === "POST" && req.url === "/v1/chat/completions") {
      chatCalls++;
      const headers: Record<string, string> = { "Content-Type": "application/json" };
      if (errorCode === "rate_limit_exceeded") headers["Retry-After"] = "5";
      res.writeHead(statusCode, headers);
      res.end(JSON.stringify({ error: { code: errorCode, message: `HTTP ${statusCode}` } }));
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("Mock server did not bind");
  return {
    profile: { baseUrl: `http://127.0.0.1:${address.port}/v1`, model, paste: fakeKey } satisfies Profile,
    chatCalls: () => chatCalls,
    close: () => new Promise<void>(resolve => { server.closeAllConnections?.(); server.close(() => resolve()); }),
  };
}

test("Electron and the real sidecar: provider errors, confirmed quota and cancelable Retry-After", async () => {
  test.setTimeout(110_000);
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-native-errors-"));
  const workspace = join(root, "ws");
  await mkdir(workspace);
  await writeFile(join(workspace, file), initial);

  for (const [code, expectedText, errorCode] of [
    [401, "Model access denied (HTTP 401)"],
    [403, "Model access denied (HTTP 403)"],
    [404, "Model endpoint not found (HTTP 404)"],
    [429, "Provider quota exhausted (HTTP 429)", "insufficient_quota"],
    [502, "Provider server error (HTTP 502)"],
    [503, "Provider server error (HTTP 503)"],
  ] as const) {
    const mock = await statusModel(code, errorCode);
    let native: NativeSession | undefined;
    try {
      const subRoot = join(root, `case-${code}`);
      await mkdir(subRoot, { mode: 0o700 });
      native = await launch(subRoot, workspace, mock.profile);
      await configure(native.page, workspace, mock.profile);
      await start(native.page, "Read message.txt and finish.", false, "read_only", "60000", "5");
      const fin = await observed(native, "finished", () => true);
      expect(fin.stop_reason).toBe("model_error");
      // S138-07: 5xx is transient and retried; auth/quota/not-found are not.
      if (code >= 500) expect(mock.chatCalls()).toBeGreaterThan(1);
      else expect(mock.chatCalls()).toBe(1);
      await openCycleDetails(native.page);
      await expect(native.page.locator(".cy-status-card h3")).toContainText(expectedText);
    } finally {
      if (native) {
        await Promise.race([native.app.close().catch(() => {}), new Promise(r => setTimeout(r, 3000))]);
      }
      await mock.close();
    }
  }

  const mock429 = await statusModel(429, "rate_limit_exceeded");
  let native429: NativeSession | undefined;
  try {
    const subRoot = join(root, "case-temporary-429");
    await mkdir(subRoot, { mode: 0o700 });
    native429 = await launch(subRoot, workspace, mock429.profile);
    await configure(native429.page, workspace, mock429.profile, "30");
    await start(native429.page, "Read message.txt and finish.", false, "read_only", "60000", "5");
    const retry = await observed(native429, "provider.retry", () => true);
    expect(retry.reason).toBe("rate_limited");
    expect(retry.delay_ms).toBe(5000);
    await openCycleDetails(native429.page);
    await expect(native429.page.getByTestId("model-wait-banner")).toContainText("Temporary rate limit");
    const cancel = status(native429.page).getByRole("button", { name: "Cancel model wait", exact: true });
    await cancel.click();
    await expect(native429.page.getByTestId("checkpoint-status")).toContainText("Checkpoint available.");
    expect(mock429.chatCalls()).toBe(1);
    const stopped = await observed(native429, "stopped", () => true);
    expect(stopped.partial).toBe(true);
  } finally {
    await native429?.app.close().catch(() => {});
    await mock429.close();
    await rm(root, { recursive: true, force: true });
  }
});

test("Electron and the real sidecar: host permission timeout never becomes an owner rejection or answer", async () => {
  test.setTimeout(60_000);
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-native-permission-timeout-"));
  const workspace = join(root, "native-permission-timeout-fixture");
  let mock: Awaited<ReturnType<typeof localModel>> | undefined;
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    const target = join(workspace, file);
    await writeFile(target, initial);
    let releaseWrite!: () => void;
    const writeGate = new Promise<void>(resolve => { releaseWrite = resolve; });
    let writeRequested!: () => void;
    const writeReached = new Promise<void>(resolve => { writeRequested = resolve; });
    mock = await localModel([
      {
        action: "write",
        params: { path: file, content: firstWrite },
        beforeSend: async () => { writeRequested(); await writeGate; },
      },
      finish("Fixture stopped after permission timeout"),
    ]);
    native = await launch(root, workspace, mock.profile);
    const session = native;
    const page = session.page;
    await configure(page, workspace, mock.profile);
    await start(page, `Change only ${file} to contain exactly one line: approved fixture wording.`, false, "ask");
    await writeReached;
    // Advance only the Electron main clock to 2 s before the sidecar's existing 120 s expires_at
    // deadline; the sidecar clock stays real and the existing broker timer expires without a sleep.
    await session.app.evaluate(() => {
      const g = globalThis as { __sqwidixPermissionDateNow?: () => number };
      const realNow = Date.now;
      g.__sqwidixPermissionDateNow = realNow;
      Date.now = () => realNow() + 118_000;
    });
    releaseWrite();
    const request = await observed(session, "permission.request", e => typeof e.cycle === "string" && typeof e.permission_id === "string");
    const cycle = String(request.cycle);
    const permissionId = String(request.permission_id);
    expect(typeof request.expires_at).toBe("string");
    expect(Date.parse(String(request.expires_at))).toBeGreaterThan(Date.now());
    await expect.poll(() => hostPendingPermission(session, cycle), { timeout: 8_000 }).not.toBeNull();
    await expect.poll(() => hostPendingPermission(session, cycle), { timeout: 10_000 }).toBeNull();
    await session.app.evaluate(() => {
      const g = globalThis as { __sqwidixPermissionDateNow?: () => number };
      if (g.__sqwidixPermissionDateNow) {
        Date.now = g.__sqwidixPermissionDateNow;
        delete g.__sqwidixPermissionDateNow;
      }
    });
    await openCycleDetails(page);
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-status", "awaiting_user_confirmation");
    await expect(permission(page)).toBeVisible();
    await expect(page.getByTestId("user-rejected-banner")).toHaveCount(0);
    await expect(page.getByText("Rejected by you")).toHaveCount(0);
    await status(page).getByRole("button", { name: "Stop", exact: true }).click();
    const stopped = await observed(session, "stopped", e => e.cycle === cycle);
    expect(stopped.partial).toBe(true);
    const resolved = (await session.events()).filter(e => e.event === "permission.resolved" && e.permission_id === permissionId);
    expect(resolved).toHaveLength(1);
    expect(resolved[0]?.decision).toBe("deny");
    expect(resolved[0]?.by).toBe("stop");
    expect(resolved.some(e => e.by === "owner")).toBe(false);
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-status", "stopped");
    await expect(page.getByTestId("user-rejected-banner")).toHaveCount(0);
    await expect(page.getByText("Rejected by you")).toHaveCount(0);
    expect(await readFile(target, "utf8")).toBe(initial);
    expect(mock.problems).toEqual([]);
  } finally {
    try { await native?.app.close(); }
    finally {
      try { await mock?.close(); }
      finally { await rm(root, { recursive: true, force: true }); }
    }
  }
});

test("Electron opt-in provider smoke: bounded edit, artifacts, and read-only resume @live", async () => {
  test.setTimeout(420_000);
  const providerTimeout = 120_000;
  const profile = liveProfile();
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-native-live-"));
  const workspace = join(root, "native-live-editor-fixture");
  const pauseWorkspace = join(root, "native-live-resume-fixture");
  let native: NativeSession | undefined;
  try {
    await mkdir(workspace);
    await mkdir(pauseWorkspace);
    const target = join(workspace, file);
    const pauseTarget = join(pauseWorkspace, file);
    await writeFile(target, initial);
    await writeFile(pauseTarget, initial);
    native = await launch(root, workspace, profile, pauseWorkspace);
    const page = native.page;
    await configure(page, workspace, profile);
    await start(page, editGoal + " The change is unambiguous; do not ask questions. Finish after the one write.", true, "ask", "5");
    const plan = await observed(native, "plan.ready", () => true, providerTimeout);
    expect(Array.isArray(plan.files_planned) && plan.files_planned.length === 1 && plan.files_planned[0] === file).toBe(true);
    expect(await readFile(target, "utf8")).toBe(initial);
    await preEdit(page).getByRole("button", { name: "Approve", exact: true }).click();
    await observed(native, "plan.approved", e => e.plan_id === plan.plan_id && e.decision === "approve");
    const request = await observed(native, "permission.request", e => e.cycle === plan.cycle, providerTimeout);
    // Approve only this bounded local write, never arbitrary provider suggestions.
    expect(Array.isArray(request.files) && request.files.length === 1 && request.files[0] === file && /^write\b/.test(String(request.action))).toBe(true);
    await permission(page).getByRole("button", { name: "Allow", exact: true }).click();
    const finished = await observed(native, "finished", e => e.cycle === plan.cycle, providerTimeout);
    expect(finished.stop_reason === "finish" && finished.partial === false).toBe(true);
    expect((await readFile(target, "utf8")) === updated).toBe(true);
    await verifyArtifacts(native, target, plan.cycle);

    await chooseWorkspace(page, pauseWorkspace);
    const lifecycleGoal = "Ask the owner one short, free-text question about whether to use the fixture wording. " +
      "After the question returns any result (including cancellation on restart), immediately finish. " +
      "Do not repeat the question, read or write files, run commands, or use the network.";
    await start(page, lifecycleGoal, false, "read_only", "5");
    const paused = await observed(native, "question", e => e.cycle !== plan.cycle, providerTimeout);
    await expect(ownerQuestion(page)).toBeVisible();
    expect((await native.events()).some(e => e.event === "permission.request" && e.cycle === paused.cycle)).toBe(false);
    await closePausedCycle(native, paused);
    native = undefined;

    native = await launch(root, pauseWorkspace, profile);
    await resumePausedCycle(native, pauseWorkspace, paused, providerTimeout);
    expect((await native.events()).some(e => e.cycle === paused.cycle && ["question", "permission.request"].includes(String(e.event)))).toBe(false);
    expect(await readdir(pauseWorkspace)).toEqual([file]);
    expect((await readFile(pauseTarget, "utf8")) === initial).toBe(true);
  } finally {
    try { await native?.app.close(); }
    finally { await rm(root, { recursive: true, force: true }); }
  }
});
