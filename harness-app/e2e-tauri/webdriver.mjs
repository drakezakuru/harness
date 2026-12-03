import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { readFile, readdir, readlink } from "node:fs/promises";
import { createServer } from "node:net";
import { basename, dirname } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const exec = promisify(execFile);
const dialogHelper = fileURLToPath(new URL("native-dialog.py", import.meta.url));
const elementId = "element-6066-11e4-a52e-4f735466cecf";

export async function waitFor(description, predicate, timeout = 15_000) {
  const stop = Date.now() + timeout;
  do {
    const result = await predicate();
    if (result) return result;
    await delay(100);
  } while (Date.now() < stop);
  throw new Error(`Timed out waiting for ${description}`);
}

export async function loopbackPorts(count) {
  const servers = [];
  try {
    for (let i = 0; i < count; i++) {
      const server = createServer();
      await new Promise((resolve, reject) => server.once("error", reject).listen(0, "127.0.0.1", resolve));
      servers.push(server);
    }
    return servers.map(server => server.address().port);
  } finally {
    await Promise.all(servers.map(server => new Promise(resolve => server.close(resolve))));
  }
}

export function startProcess(name, args, env) {
  // A dedicated group keeps cleanup scoped to our driver, WebKit and fixture app.
  const child = spawn(name, args, { env, detached: true, stdio: ["ignore", "ignore", "pipe"] });
  let failure;
  let stderr = "";
  child.stderr.setEncoding("utf8");
  child.stderr.on("data", value => { stderr = (stderr + value).slice(-6_000); });
  const ended = new Promise(resolve => {
    child.once("error", error => { failure = error; resolve(); });
    child.once("exit", resolve);
  });
  return {
    check() {
      if (failure || child.exitCode !== null || child.signalCode !== null) {
        throw new Error(`${name} exited before the native test finished (${failure?.message ?? child.exitCode ?? child.signalCode})`);
      }
    },
    log: () => stderr,
    async close() {
      if (!child.pid) return;
      try { process.kill(-child.pid, "SIGTERM"); } catch (e) { if (e.code !== "ESRCH") throw e; }
      // Give both intermediary and native WebDriver a bounded opportunity to exit.
      await Promise.race([ended, delay(2_000, undefined, { ref: false })]);
      try { process.kill(-child.pid, "SIGKILL"); } catch (e) { if (e.code !== "ESRCH") throw e; }
    },
  };
}

async function request(base, method, path, body, timeout = 15_000) {
  const response = await fetch(`${base}${path}`, {
    method, headers: { "content-type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body), signal: AbortSignal.timeout(timeout),
  });
  const { value } = await response.json();
  if (!response.ok || value?.error) {
    // Never include raw web content or provider payloads in failure output.
    throw new Error(`WebDriver ${method} ${path} failed (${response.status}, ${value?.error ?? "unknown"})`);
  }
  return value;
}

export class WebDriverSession {
  static async open(base, binary) {
    const { sessionId } = await request(base, "POST", "/session", {
      capabilities: { alwaysMatch: { "tauri:options": { application: binary } } },
    }, 45_000);
    assert.ok(sessionId, "tauri-driver did not return a WebDriver session ID");
    return new WebDriverSession(base, sessionId);
  }

  constructor(base, id) {
    this.base = base;
    this.path = `/session/${encodeURIComponent(id)}`;
  }

  command(method, path, body) { return request(this.base, method, this.path + path, body); }
  close() { return this.command("DELETE", ""); }
  eval(fn, ...args) { return this.command("POST", "/execute/sync", { script: `return (${fn})(...arguments)`, args }); }
  evalAsync(fn, ...args) { return this.command("POST", "/execute/async", { script: `(${fn})(...arguments)`, args }); }

  find(scope, selector, name, enabled = false) {
    return this.eval((scope, selector, name, enabled) => {
      const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === "visible";
      const clean = value => (value ?? "").replace(/\s+/g, " ").trim();
      const labelText = label => {
        const copy = label.cloneNode(true);
        copy.querySelectorAll("input, textarea, select").forEach(control => control.remove());
        return copy.textContent;
      };
      const accessibleName = el => clean(el.getAttribute("aria-label")
        ?? (el.labels?.length ? Array.from(el.labels, labelText).join(" ") : el.innerText));
      return Array.from(document.querySelectorAll(scope)).filter(visible)
        .flatMap(el => Array.from(el.querySelectorAll(selector)))
        .find(el => visible(el) && (name === null || accessibleName(el) === name)
          && (!enabled || !el.matches(":disabled,[aria-disabled='true']"))) ?? null;
    }, scope, selector, name ?? null, enabled);
  }

  locate(scope, selector, name, enabled = false) {
    return waitFor(`${name ?? selector} in ${scope}`, () => this.find(scope, selector, name, enabled));
  }

  async click(scope, name, selector = "button") {
    const element = await this.locate(scope, selector, name, true);
    assert.ok(element[elementId], "WebDriver did not return a W3C element reference");
    await this.command("POST", `/element/${element[elementId]}/click`, {});
  }

  async input(scope, name, value, selector = "input:not([type='checkbox']),textarea,select") {
    const element = await this.locate(scope, selector, name, true);
    await this.eval((el, value) => {
      // Supply form input, not application state. Using the native prototype setter
      // ensures React receives the same input/change events as editing the control.
      el.focus();
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value").set.call(el, value);
      el.dispatchEvent(new Event(el.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
    }, element, value);
    assert.equal(await this.eval(el => el.value, element), value, `The renderer rejected ${name}`);
  }

  content(selector, substring) {
    return waitFor(`${substring} in ${selector}`, () => this.eval((selector, substring) =>
      Array.from(document.querySelectorAll(selector)).some(el => el.getClientRects().length && el.innerText?.includes(substring)),
    selector, substring));
  }
}

export async function readyDriver(base, driver) {
  await waitFor("the loopback tauri-driver and WebKitWebDriver /status", async () => {
    driver.check();
    try { return (await request(base, "GET", "/status", undefined, 500))?.ready === true; }
    catch { return false; }
  });
}

export class NativeWindow {
  constructor(env, python) {
    this.env = env;
    this.python = python;
  }

  async xdo(...args) {
    return (await exec("xdotool", args, { env: this.env, timeout: 3_000 })).stdout.trim();
  }

  async visibleWindow(title) {
    const regex = `^${title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}$`;
    try { return (await this.xdo("search", "--onlyvisible", "--name", regex)).split("\n").filter(Boolean).at(-1); }
    catch (error) { if (error.code !== 1) throw error; return null; }
  }

  async named(title) {
    return waitFor(`the GTK window “${title}”`, () => this.visibleWindow(title));
  }

  async main(binary) {
    const window = await this.named("Sqwidix — Workspace");
    const pid = Number(await this.xdo("getwindowpid", window));
    assert.ok(Number.isSafeInteger(pid) && pid > 1, "Native application window has no X11 PID");
    assert.equal(await readlink(`/proc/${pid}/exe`), binary, "WebDriver window must belong to the expected Tauri executable");
    this.window = window;
    this.pid = pid;
    return pid;
  }

  async pick(title, path) {
    const window = await this.named(title);
    assert.equal(Number(await this.xdo("getwindowpid", window)), this.pid);
    const manipulate = (verb, value) => exec(this.python,
      ["-I", dialogHelper, String(this.pid), title, verb, value], { env: this.env, timeout: 15_000 });
    if (dirname(path) === this.env.HOME) {
      // GTK's Home shortcut navigates without racing the path entry's completion popup.
      await this.xdo("windowactivate", "--sync", window, "key", "--clearmodifiers", "alt+Home");
      const { stdout } = await manipulate("picker-row-position", basename(path));
      const [x, y] = stdout.trim().split(/\s+/);
      await this.xdo("mousemove", x, y, "click", "1");
    } else {
      await this.xdo("windowactivate", "--sync", window, "key", "--clearmodifiers", "ctrl+l");
      await manipulate("location", path);
      await this.xdo("key", "--clearmodifiers", "Return");
    }
    if (await this.visibleWindow(title)) await manipulate("accept-picker", "");
    await waitFor("the native file picker to close", async () => !(await this.visibleWindow(title)), 5_000);
  }

  async consent(label = "Allow once") {
    const title = "Confirm action";
    const window = await this.named(title);
    assert.equal(Number(await this.xdo("getwindowpid", window)), this.pid);
    await exec(this.python, ["-I", dialogHelper, String(this.pid), title, "button", label], { env: this.env, timeout: 15_000 });
  }

  async closeFromWindowManager() {
    // Unlike Delete Session, closing via the window manager runs Tauri's CloseRequested path.
    await this.xdo("windowactivate", "--sync", this.window, "key", "--clearmodifiers", "alt+F4");
    await waitFor("the native application process to exit", () => processExited(this.pid));
  }
}

export async function processExited(pid) {
  try { return /\) Z /.test(await readFile(`/proc/${pid}/stat`, "utf8")); }
  catch (error) { if (error.code === "ENOENT") return true; throw error; }
}

async function procText(path) {
  return readFile(path, "utf8").catch(error => {
    if (error.code === "ENOENT" || error.code === "ESRCH") return "";
    throw error;
  });
}

async function childrenOf(pid) {
  const threads = await readdir(`/proc/${pid}/task`).catch(error => {
    if (error.code === "ENOENT" || error.code === "ESRCH") return [];
    throw error;
  });
  const lists = await Promise.all(threads.map(tid => procText(`/proc/${pid}/task/${tid}/children`)));
  return [...new Set(lists.join(" ").trim().split(/\s+/).filter(Boolean))];
}

export async function activeSidecar(pid) {
  return waitFor("the app's real sidecar child process", async () => {
    for (const child of await childrenOf(pid)) {
      const cmdline = await procText(`/proc/${child}/cmdline`);
      if (cmdline.split("\0").includes("sidecar")) return Number(child);
    }
    return false;
  });
}

export async function sandboxedWebProcess(pid) {
  const hostStatus = await procText(`/proc/${pid}/status`);
  const hostDepth = hostStatus.match(/^NSpid:\s+([\t 0-9]+)$/m)?.[1]?.trim().split(/\s+/).length;
  assert.ok(hostDepth, "Expected the Tauri process's Linux PID namespace");
  return waitFor("the app's WebKit content process with a sandbox filter and nested PID namespace", async () => {
    const queue = await childrenOf(pid);
    for (const child of queue) {
      const cmdline = await procText(`/proc/${child}/cmdline`);
      if (basename(cmdline.split("\0")[0]) === "WebKitWebProcess") {
        const status = await procText(`/proc/${child}/status`);
        const depth = status.match(/^NSpid:\s+([\t 0-9]+)$/m)?.[1]?.trim().split(/\s+/).length ?? 0;
        if (/^Seccomp:\s+2$/m.test(status) && /^NoNewPrivs:\s+1$/m.test(status) && depth > hostDepth) return Number(child);
      }
      queue.push(...await childrenOf(child));
    }
    return false;
  });
}
