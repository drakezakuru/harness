import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { access, lstat, mkdir, mkdtemp, readFile, readdir, realpath, rm, stat, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { basename, isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";
import { activeSidecar, loopbackPorts, NativeWindow, processExited, readyDriver, sandboxedWebProcess, startProcess, waitFor, WebDriverSession } from "./webdriver.mjs";

const file = "message.txt";
const initial = "original fixture wording\n";
const writes = ["first fixture revision\n", "second fixture revision\n", "third fixture revision\n"];
const revision = "Revise the plan to change only message.txt.";
const answer = "Use the three approved fixture revisions.";
const editGoal = `Change only ${file} by writing the three approved fixture revisions in sequence. Do not run commands, access the network, or change any other file. For the plan, list only ${file}.`;
const pauseGoal = "Ask the owner to confirm the fixture wording before continuing this read-only review.";
const region = name => `[aria-label="${name}"]`;
const projects = region("Projects");
const settings = "dialog.studio-settings[open]";
const status = region("Cycle status");
const preEdit = region("Pre-edit plan review");
const ownerQuestion = region("Owner question");
const permission = region("Permission request");
const rewind = region("Rewind timeline");
const preview = region("Three-way rollback preview");
const launchCard = region("Cycle launch configuration");
const folderTitle = "Выберите рабочую папку проекта";

const reply = (action, params, requires) => ({ action, params, requires });
const finish = (summary, files, requires) => reply("finish", { summary, ...(files ? { report: { files_planned: files, risks: [] } } : {}) }, requires);
const question = (text, requires) => reply("ask_user", { text }, requires);

async function localModel(keyPath) {
  const fakeKey = `fixture-model-${randomUUID()}`;
  const model = "native-fixture-model";
  const keyContents = `SQWIDIX_API_KEY=${fakeKey}\n`;
  await writeFile(keyPath, keyContents, { mode: 0o600, flag: "wx" });
  const replies = [
    finish("Fixture initial plan", [file], "Read-only planning phase"),
    finish("Fixture revised plan", [file], revision),
    question("Which fixture wording should be used?", "Owner-approved plan"),
    ...writes.map((content, index) => reply("write", { path: file, content }, index === 0 ? answer : undefined)),
    finish("Fixture edit completed"),
  ];
  const calls = [];
  const errors = [];
  const failures = { status: 0, calls: 0, code: undefined, retryAfter: undefined };
  const fallbackModel = "native-fallback-model";
  let probes = 0;
  function send(res, status, body, headers = {}) {
    res.writeHead(status, { "Content-Type": "application/json", ...headers });
    res.end(JSON.stringify(body));
  }
  function reject(res, reason, status = 400) {
    errors.push(reason);
    send(res, status, {});
  }
  const server = createServer((req, res) => {
    void handle(req, res).catch(() => reject(res, "Malformed mock model request"));
  });
  async function handle(req, res) {
    const fallback = req.url === "/fallback/v1/chat/completions";
    if (!fallback && req.headers.authorization !== `Bearer ${fakeKey}`) return reject(res, "Missing fixture authorization", 401);
    if (req.method === "GET" && req.url === "/v1/models") {
      probes++;
      return send(res, 200, { object: "list", data: [{ id: model, object: "model" }] });
    }
    if (req.method !== "POST" || (!fallback && req.url !== "/v1/chat/completions")) return reject(res, "Unexpected route", 404);
    let body = "";
    for await (const chunk of req) {
      body += String(chunk);
      if (body.length > 1_000_000) throw new Error("Fixture request too large");
    }
    const data = JSON.parse(body);
    if (!fallback && failures.status) {
      failures.calls++;
      return send(res, failures.status, { error: { code: failures.code, message: `HTTP ${failures.status}` } },
        failures.retryAfter ? { "Retry-After": failures.retryAfter } : {});
    }
    const next = replies[0];
    if (data.model !== (fallback ? fallbackModel : model) || !next || !Array.isArray(data.messages) ||
        (next.requires && !data.messages.some(message => typeof message.content === "string" && message.content.includes(next.requires)))) {
      return reject(res, `Unexpected model, call count, or expected phase input at completion request ${calls.length + 1}`);
    }
    replies.shift();
    calls.push(next.action);
    send(res, 200, {
      choices: [{ message: { content: JSON.stringify({ action: next.action, params: next.params }) } }],
      usage: { prompt_tokens: 23, completion_tokens: 11, total_tokens: 34 },
    });
  }
  await new Promise((resolve, reject) => server.once("error", reject).listen(0, "127.0.0.1", resolve));
  return {
    fakeKey, keyContents, model, baseUrl: `http://127.0.0.1:${server.address().port}/v1`, keyPath,
    failures, fallbackModel, fallbackUrl: `http://127.0.0.1:${server.address().port}/fallback/v1`,
    get probes() { return probes; }, replies, calls, errors,
    close: () => new Promise((resolve, reject) => {
      server.close(error => error ? reject(error) : resolve());
      server.closeAllConnections();
    }),
  };
}

async function executable(path, variable) {
  if (!path || !isAbsolute(path)) throw new Error(`${variable} must name an absolute executable path`);
  await access(path, constants.X_OK).catch(() => { throw new Error(`Executable for ${variable} is missing or not executable: ${path}`); });
  return realpath(path);
}

async function isolatedEnv(root, cli) {
  const env = {};
  for (const key of ["PATH", "DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "USER", "LOGNAME"]) {
    if (process.env[key]) env[key] = process.env[key];
  }
  assert.ok(env.DISPLAY && env.DBUS_SESSION_BUS_ADDRESS, "Use scripts/test-e2e-tauri.mjs for the isolated Xvfb/D-Bus session");
  Object.assign(env, {
    LANG: "C.UTF-8", LC_ALL: "C.UTF-8", GDK_BACKEND: "x11", NO_AT_BRIDGE: "0",
    SQWIDIX_CLI: cli, SQWIDIX_OWNER_API_BASE: "https://127.0.0.1:1",
  });
  for (const [key, leaf] of Object.entries({ HOME: "home", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache",
    XDG_DATA_HOME: "data", XDG_STATE_HOME: "state", XDG_RUNTIME_DIR: "run", TMPDIR: "tmp" })) {
    env[key] = join(root, leaf);
    await mkdir(env[key], { mode: 0o700 });
  }
  return env;
}

function artifact(content) {
  try {
    const parsed = JSON.parse(content);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) return parsed;
  } catch { /* Do not disclose document content on a parse failure. */ }
  throw new Error("Expected a JSON object from a native artifact");
}

async function onlyJson(dir) {
  const names = (await readdir(dir)).filter(name => name.endsWith(".json"));
  assert.equal(names.length, 1, `Expected exactly one JSON artifact in ${basename(dir)}`);
  return join(dir, names[0]);
}

async function selectFolder(web, path, native) {
  if (native) {
    await web.click(projects, "Choose folder");
    await native.pick(folderTitle, path);
  } else {
    await web.click(projects, basename(path));
  }
  await waitFor(`selection of ${basename(path)}`, () => web.eval((scope, name) =>
    Array.from(document.querySelectorAll(`${scope} button[aria-pressed="true"]`)).some(btn => btn.getAttribute("aria-label") === name), projects, basename(path)));
}

async function configure(web, native, workspace, model, dataDir) {
  await selectFolder(web, workspace, native);
  await web.click("body", "Settings");
  await web.click(settings, "Model", "[role='tab']");
  await web.input(settings, "Base URL", model.baseUrl);
  await web.input(settings, "Model ID", model.model);
  await web.input(settings, "Paste API key", model.fakeKey, "input[type=password]");
  await web.click(settings, "Save model");
  await native.consent("Cancel");
  await web.content(`${settings} [role=alert]`, "Canceled.");
  const profile = join(dataDir, "shell.json");
  const credentials = join(dataDir, "sessions", "model-credentials");
  assert.ok(!artifact(await readFile(profile, "utf8")).modelProfile, "Declining the native save must not persist the model");
  assert.equal(model.probes, 0);
  await web.click(settings, "Test model");
  await native.consent();
  await web.content(settings, "Catalog reached (HTTP 200)");
  assert.equal(model.probes, 1);
  await assert.rejects(lstat(credentials), { code: "ENOENT" });
  assert.ok(!artifact(await readFile(profile, "utf8")).modelProfile, "Testing the staged credential must not persist it");
  await web.click(settings, "Save model");
  await native.consent();
  await web.content(settings, "Model profile saved.");
  assert.equal(model.probes, 1, "Saving a model profile must not contact the provider");
  const names = await readdir(credentials);
  assert.equal(names.length, 1, "One native-approved managed key is expected");
  const key = join(credentials, names[0]);
  const keyInfo = await lstat(key);
  assert.ok(keyInfo.isFile() && (keyInfo.mode & 0o777) === 0o600, "The managed key must be a regular 0600 file");
  assert.ok((await readFile(key, "utf8")) === model.keyContents, "The managed key must match the pasted credential");
  assert.ok(!(await readFile(profile, "utf8")).includes(model.fakeKey), "The model profile must not contain the credential value");
  await web.click(settings, "General", "[role='tab']");
  const real = await web.locate(settings, "input[type=checkbox]", "Use real cycles", true);
  assert.equal(await web.eval(el => el.checked, real), false, "The isolated app should initially use simulation");
  await web.click(settings, "Use real cycles", "input[type=checkbox]");
  assert.equal(await web.eval(el => el.checked, real), true);
  await web.click(settings, "Close settings");
}

async function start(web, goal, plan, mode, minutes = "2") {
  await web.click("body", "Cycle");
  await web.input(launchCard, "Goal", goal);
  await web.input(launchCard, "Cycle permission mode", mode);
  await web.input(launchCard, "Network policy", "denied");
  await web.input(launchCard, "Deadline mode", "minutes");
  await web.input(launchCard, "Minutes (1..1440)", minutes);
  const name = "Plan before edit (read-only first)";
  const check = await web.locate(launchCard, "input[type=checkbox]", name);
  if (await web.eval(el => el.checked, check) !== plan) await web.click(launchCard, name, "input[type=checkbox]");
  assert.equal(await web.eval(el => el.checked, check), plan);
  await web.click(launchCard, "Start");
}

async function watchBridge(web) {
  await waitFor("the packaged renderer and injected Tauri bridge", () => web.eval(() =>
    location.protocol === "tauri:" && location.hostname === "localhost" &&
    !window.__TAURI__ && typeof window.harnessDesktop?.rpc === "function" && typeof window.harnessDesktop?.onEvent === "function"));
  const info = await web.evalAsync(done => { window.harnessDesktop.rpc({ type: "app.info" }).then(done); });
  assert.equal(info?.data?.platform, "linux");
  assert.ok(info.data.operations.includes("cycle.start"));
  await web.eval(() => {
    const trace = [];
    window.__sqwidixNativeTestTrace = trace;
    window.harnessDesktop.onEvent(event => {
      if (event.kind === "cycle") trace.push(event.envelope);
      if (event.kind === "state" && event.op === "cycle.start") trace.push({ event: `stream.${event.state}` });
    });
  });
}

async function observed(web, name, match = () => true) {
  return waitFor(`native bridge event: ${name}`, async () => {
    const events = await web.eval(() => window.__sqwidixNativeTestTrace);
    return events.find(event => event.event === name && match(event));
  });
}

function sameCycle(event) {
  assert.match(event.cycle, /^c-[0-9a-f-]+$/i);
  return e => e.cycle === event.cycle;
}

async function reliabilitySettings(web, native, wait, fallback) {
  await web.click("body", "Settings");
  await web.click(settings, "Model", "[role='tab']");
  if (!await web.eval(sel => document.querySelector(`${sel} summary`)?.parentElement?.open, settings)) {
    await web.click(settings, null, "summary");
  }
  await web.input(settings, "Wait window (s)", wait);
  if (fallback) {
    await web.input(settings, "Fallback Base URL (optional)", fallback.fallbackUrl);
    await web.input(settings, "Fallback Model ID (optional)", fallback.fallbackModel);
  }
  await web.click(settings, "Save model");
  await native.consent();
  await web.content(settings, "Model profile saved.");
  await web.click(settings, "Close settings");
}

async function verifyProviderParity(web, native, model) {
  const goal = "Review message.txt using the fixture provider.";
  await reliabilitySettings(web, native, "0");
  const handled = new Set((await web.eval(() => window.__sqwidixNativeTestTrace)).map(e => e.cycle));
  async function run(mode = "read_only") {
    await start(web, goal, false, mode, "5");
    const cycle = await observed(web, "cycle.started", e => !handled.has(e.cycle));
    handled.add(cycle.cycle);
    return sameCycle(cycle);
  }
  for (const [statusCode, heading, code] of [
    [401, "Model access denied (HTTP 401)"],
    [403, "Model access denied (HTTP 403)"],
    [404, "Model endpoint not found (HTTP 404)"],
    [429, "Provider quota exhausted (HTTP 429)", "insufficient_quota"],
    [502, "Provider server error (HTTP 502)"],
    [503, "Provider server error (HTTP 503)"],
  ]) {
    Object.assign(model.failures, { status: statusCode, calls: 0, code });
    const match = await run();
    assert.equal((await observed(web, "finished", match)).stop_reason, "model_error");
    // S138-07: 5xx is transient and retried; auth/quota/not-found are not.
    if (statusCode >= 500) assert.ok(model.failures.calls > 1, `HTTP ${statusCode} not retried as transient`);
    else assert.equal(model.failures.calls, 1, `HTTP ${statusCode} must not be retried`);
    await web.content(`${status} h3`, heading);
  }
  await reliabilitySettings(web, native, "30");
  Object.assign(model.failures, { status: 429, calls: 0, code: "rate_limit_exceeded", retryAfter: "5" });
  const retrying = await run();
  const retry = await observed(web, "provider.retry", retrying);
  assert.equal(retry.reason, "rate_limited");
  assert.equal(retry.delay_ms, 5000);
  await web.content('[data-testid="model-wait-banner"]', "Temporary rate limit");
  await web.click(status, "Cancel model wait");
  assert.equal((await observed(web, "stopped", retrying)).partial, true);
  assert.equal(model.failures.calls, 1);
  await web.content('[data-testid="checkpoint-status"]', "Checkpoint available.");
  Object.assign(model.failures, { code: "insufficient_quota", retryAfter: undefined });

  await reliabilitySettings(web, native, "0", model);
  model.replies.push(
    reply("spawn", { role: "reviewer", goal: "Review the fixture wording." }),
    reply("wait_children", {}),
    reply("finish", { summary: "Fixture reviewer finished", report: { findings: [], verdict: "pass" } }),
    finish("Fixture lead finished"),
  );
  const fallbackCycle = await run("ask");
  const switched = await observed(web, "provider.fallback", e => fallbackCycle(e) && e.to_model === model.fallbackModel);
  assert.equal(switched.reason, "quota_exhausted");
  await web.click(permission, "Allow once");
  const child = await observed(web, "child.started", fallbackCycle);
  const done = await observed(web, "child.finished", e => fallbackCycle(e) && e.child_id === child.child_id);
  assert.equal(done.status, "completed");
  assert.equal((await observed(web, "finished", fallbackCycle)).stop_reason, "finish");
  await web.content('[data-testid="model-wait-banner"]', model.fallbackModel);
  await web.content('[aria-label="Subagents"] [role="listitem"]', "Fixture reviewer finished");
  assert.deepEqual(model.errors, []);
  assert.equal(model.replies.length, 0);
}

async function disk(path, expected, stage) {
  assert.equal(await readFile(path, "utf8"), expected, `Unexpected file bytes ${stage}`);
}

async function edit(web, native, workspace, model) {
  const target = join(workspace, file);
  await start(web, editGoal, true, "ask");
  await observed(web, "stream.running");
  const started = await observed(web, "cycle.started");
  const matches = sameCycle(started);
  const first = await observed(web, "plan.ready", matches);
  await web.content(preEdit, "Fixture initial plan");
  await disk(target, initial, "before plan approval");
  await web.input(preEdit, "Revision note", revision);
  await web.click(preEdit, "Steer plan");
  await native.consent();
  await observed(web, "plan.approved", e => matches(e) && e.plan_id === first.plan_id && e.decision === "revise");
  const revised = await observed(web, "plan.ready", e => matches(e) && e.plan_id !== first.plan_id);
  await web.content(preEdit, "Fixture revised plan");
  await disk(target, initial, "after the revised read-only plan");
  await web.click(preEdit, "Approve edits");
  await native.consent();
  await observed(web, "plan.approved", e => matches(e) && e.plan_id === revised.plan_id && e.decision === "approve");

  const asked = await observed(web, "question", matches);
  await web.content(ownerQuestion, "Which fixture wording should be used?");
  await disk(target, initial, "while the owner's question is pending");
  await web.input(ownerQuestion, "Custom answer", answer);
  await web.click(ownerQuestion, "Send answer");
  await observed(web, "question.answered", e => matches(e) && e.question_id === asked.question_id && e.by === "owner");
  await waitFor("the answered card to disappear", async () => !(await web.eval(sel => !!document.querySelector(sel), ownerQuestion)));

  const granted = new Set();
  for (let i = 0; i < writes.length; i++) {
    const request = await observed(web, "permission.request", e => matches(e) && !granted.has(e.permission_id));
    assert.ok(request.permission_id);
    await web.content(permission, file);
    await disk(target, i === 0 ? initial : writes[i - 1], `before write ${i + 1} received consent`);
    await web.click(permission, "Allow once");
    await observed(web, "permission.resolved", e => matches(e) && e.permission_id === request.permission_id && e.decision === "allow_once");
    granted.add(request.permission_id);
    await waitFor(`approved write ${i + 1} on disk`, async () => (await readFile(target, "utf8")) === writes[i]);
  }
  const done = await observed(web, "finished", matches);
  assert.ok(done.partial === false && done.stop_reason === "finish", "The real edit must finish successfully, not partially");
  await web.content(`${status} h3`, "Cycle completed");
  await disk(target, writes.at(-1), "after the edit completed");
  assert.deepEqual((await readdir(workspace)).filter(name => name !== ".sqwidix" && name !== ".harness"), [file]);
  assert.deepEqual(model.calls, ["finish", "finish", "ask_user", "write", "write", "write", "finish"]);
  return started.cycle;
}

async function verifyArtifacts(web, native, workspace, sessions, cycle, fakeKey) {
  const target = join(workspace, file);
  await web.click(status, "View cycle diff");
  await web.content(`${region("Cycle file changes")} li`, `${file} · modified`);
  await web.click(rewind, "Before cycle");
  await web.click(rewind, "Preview rollback");
  await web.content(preview, file);
  await web.content(preview, "safe");
  await disk(target, writes[2], "after read-only baseline preview");
  await web.click(preview, "Apply rollback");
  await native.consent("Cancel");
  await web.locate(preview, "button", "Apply rollback", true);
  await disk(target, writes[2], "after native rollback cancellation");

  // The last write isn't a useful restore point: require the real renderer to offer
  // the second blob-backed write, then prove apply restores those precise bytes.
  const second = 'button[data-write-seq="2"]';
  await web.click(rewind, null, second);
  await web.click(rewind, "Preview rollback");
  await web.content(preview, file);
  await web.content(preview, "safe");
  await disk(target, writes[2], "after previewing write #2");
  await web.click(preview, "Apply rollback");
  await native.consent();
  await web.content(rewind, "Applied: 1 · Kept: 0");
  await disk(target, writes[1], "after rolling back to write #2");

  await web.input(status, "Export format", "json");
  await web.click(status, "Export cycle");
  await native.consent();
  const output = await web.locate(status, "textarea", "Cycle export content");
  const exported = await web.eval(el => el.value, output);
  const report = artifact(exported);
  assert.ok(report.files?.includes(file) && report.summary?.length > 0, "Export must contain the real cycle summary and changed file");
  const reportPath = await onlyJson(join(sessions, "exports"));
  assert.ok(basename(reportPath).startsWith(`${cycle}-`));
  assert.ok(await readFile(reportPath, "utf8") === exported, "UI must display the on-disk export, byte-for-byte");

  await web.click("body", "Settings");
  await web.click(settings, "Data", "[role='tab']");
  await web.click(settings, "Create diagnostics bundle");
  await native.consent();
  await web.content(`${settings} [role=status]`, "Redacted diagnostics bundle ready:");
  const diagnostics = await onlyJson(join(sessions, "diagnostics"));
  for (const path of [reportPath, diagnostics]) {
    const content = await readFile(path, "utf8");
    assert.equal((await stat(path)).mode & 0o077, 0, "Artifact must not be group/world-readable");
    assert.equal(artifact(content).version, 1);
    assert.ok(!content.includes(fakeKey) && !/Authorization|(?:HARNESS|SQWIDIX)_API_KEY/.test(content), "Artifact contains unredacted credential material");
  }
  await web.click(settings, "Close settings");
}

function checkpointPath(sessions, event) {
  assert.match(event.session, /^[A-Za-z0-9._-]+$/);
  assert.ok(event.session !== "." && event.session !== "..");
  return join(sessions, event.session, "checkpoint.json");
}

async function main() {
  const appDefault = fileURLToPath(new URL("../src-tauri/target/release/sqwidix-desktop", import.meta.url));
  const cliDefault = fileURLToPath(new URL("../../harness/.venv/bin/sqwidix", import.meta.url));
  const binary = await executable(process.env.SQWIDIX_E2E_TAURI_APP ?? appDefault, "SQWIDIX_E2E_TAURI_APP");
  const cli = await executable(process.env.SQWIDIX_CLI ?? process.env.HARNESS_CLI ?? cliDefault, "SQWIDIX_CLI");
  const driverBin = process.env.SQWIDIX_E2E_TAURI_DRIVER ? await executable(process.env.SQWIDIX_E2E_TAURI_DRIVER, "SQWIDIX_E2E_TAURI_DRIVER") : "tauri-driver";
  const webkitBin = process.env.SQWIDIX_E2E_WEBKIT_DRIVER ? await executable(process.env.SQWIDIX_E2E_WEBKIT_DRIVER, "SQWIDIX_E2E_WEBKIT_DRIVER") : null;
  const python = await executable(process.env.SQWIDIX_E2E_ATSPI_PYTHON ?? "/usr/bin/python3", "SQWIDIX_E2E_ATSPI_PYTHON");
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-tauri-native-"));
  let wm, driver, web, model;
  let stage = "isolated test setup";
  try {
    const env = await isolatedEnv(root, cli);
    // Put both visible fixture folders in the chooser's initial Home location.
    const workspace = join(env.HOME, "native-editor-fixture");
    const pauseWorkspace = join(env.HOME, "native-resume-fixture");
    execFileSync(python, ["-I", "-c", "import pyatspi"], { env, stdio: "ignore", timeout: 5_000 });
    execFileSync("xdotool", ["version"], { env, stdio: "ignore", timeout: 5_000 });
    const dataDir = join(env.XDG_DATA_HOME, "com.drakuru.sqwidix");
    const sessions = join(dataDir, "sessions");
    await mkdir(workspace);
    await mkdir(pauseWorkspace);
    await writeFile(join(workspace, file), initial);
    await writeFile(join(pauseWorkspace, file), initial);
    model = await localModel(join(root, "fixture-provider.key"));
    wm = startProcess("openbox", ["--sm-disable"], env);

    async function launch() {
      const [port, nativePort] = await loopbackPorts(2);
      const base = `http://127.0.0.1:${port}`;
      driver = startProcess(driverBin, ["--port", String(port), "--native-port", String(nativePort),
        ...(webkitBin ? ["--native-driver", webkitBin] : [])], env);
      await readyDriver(base, driver);
      wm.check();
      web = await WebDriverSession.open(base, binary);
      const window = new NativeWindow(env, python);
      await window.main(binary);
      await watchBridge(web);
      await sandboxedWebProcess(window.pid);
      return window;
    }

    stage = "packaged renderer and native model setup";
    let native = await launch();
    await configure(web, native, workspace, model, dataDir);
    console.log("Native Tauri: folder picker, model consent rejection, profile save, and provider probe passed");
    stage = "plan, question, and three writes through the live renderer";
    const cycle = await edit(web, native, workspace, model);
    console.log("Native Tauri: real cycle started, revised, approved, answered, and completed three individually approved writes");
    stage = "native diff, target rewind, export, and diagnostics";
    await verifyArtifacts(web, native, workspace, sessions, cycle, model.fakeKey);
    console.log("Native Tauri: diff, rollback cancellation and write #2 restore, export, and diagnostics verified");

    stage = "graceful window close with a live sidecar question";
    await selectFolder(web, pauseWorkspace, native);
    model.replies.push(question("Is the fixture ready to resume?"));
    await start(web, pauseGoal, false, "read_only");
    const paused = await observed(web, "question", frame => frame.cycle !== cycle);
    await web.content(ownerQuestion, "Is the fixture ready to resume?");
    const pausedPid = await activeSidecar(native.pid);
    const checkpoint = checkpointPath(sessions, paused);
    console.log("Native Tauri: closing the window with a pending sidecar question");
    await native.closeFromWindowManager();
    await waitFor("the paused cycle's sidecar to exit without leaking a process", () => processExited(pausedPid));
    const closed = artifact(await readFile(checkpoint, "utf8"));
    assert.ok(closed.clean_close === true && closed.finished === false, "Window close must persist a clean, unfinished checkpoint");
    await disk(join(pauseWorkspace, file), initial, "after graceful close");
    console.log("Native Tauri: paused sidecar exited and persisted a clean checkpoint");
    // The window manager already closed the app. Start a new driver for the fresh app.
    await driver.close();
    driver = undefined;

    stage = "restart and resume the same on-disk cycle";
    async function checkProfileEntry(path) {
      const info = await lstat(path);
      const required = info.isDirectory() ? 0o700 : 0o400;
      const mode = info.mode & 0o777;
      assert.ok((info.isDirectory() || (info.isFile() && info.nlink === 1)) &&
        info.uid === process.getuid() && !(mode & 0o022) && (mode & required) === required,
      `Unsafe isolated profile entry: ${path.slice(dataDir.length)} (${mode.toString(8)}, links=${info.nlink})`);
      if (info.isDirectory()) {
        for (const name of await readdir(path)) await checkProfileEntry(join(path, name));
      }
    }
    await checkProfileEntry(join(dataDir, "shell.json"));
    await checkProfileEntry(sessions);
    model.replies.push(finish("Fixture resumed and completed"));
    native = await launch();
    await selectFolder(web, pauseWorkspace);
    await web.click(status, "Resume");
    await web.click(launchCard, "Resume from checkpoint");
    await observed(web, "cycle.resumed", sameCycle(paused));
    const completed = await observed(web, "finished", sameCycle(paused));
    assert.ok(completed.partial === false && completed.stop_reason === "finish", "Resumed cycle must finish without partial effects");
    await web.content(`${status} h3`, "Cycle completed");
    assert.deepEqual(model.errors, []);
    assert.equal(model.replies.length, 0, "All expected provider completions must be consumed");
    assert.deepEqual(model.calls, ["finish", "finish", "ask_user", "write", "write", "write", "finish", "ask_user", "finish"]);
    await disk(join(workspace, file), writes[1], "after app restart and resume");
    await disk(join(pauseWorkspace, file), initial, "after read-only resume");
    stage = "provider status, retry cancellation, fallback, and child lifecycle";
    await verifyProviderParity(web, native, model);
    console.log("Native Tauri: HTTP 401/503/429, fallback, and child lifecycle verified");
    await native.closeFromWindowManager();
    console.log("Native Tauri: real native close stopped the sidecar, and a fresh app resumed its persisted cycle");
  } catch (error) {
    // Drivers run with only the isolated test environment and synthetic model key.
    const log = (driver?.log() ?? "").replaceAll(model?.fakeKey ?? "never-match-placeholder", "<redacted>").trim();
    if (log) console.error(`Native driver stderr:\n${log}`);
    throw new Error(`Tauri native acceptance failed during ${stage}: ${error.message}`, { cause: error });
  } finally {
    try { await driver?.close(); }
    finally {
      try { await wm?.close(); }
      finally {
        try { await model?.close(); }
        finally { await rm(root, { force: true, recursive: true }); }
      }
    }
  }
}

await main();
