// Electron main process: hardened BrowserWindow (`contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`),
// strict senderFrame/navigation validation, native confirmation & unlock dialogs, and orderly checkpoint shutdown.
import { app, BrowserWindow, dialog, ipcMain, Menu, shell, type OpenDialogOptions } from "electron";
import { AsyncLocalStorage } from "node:async_hooks";
import { accessSync, constants, existsSync, lstatSync, readFileSync, realpathSync } from "node:fs";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { EVENT_CHANNEL, RPC_CHANNEL } from "../shared/ipc";
import { LocalFolderBridge } from "./bridge";
import { desktopEnv, resolveDesktopDataDir } from "./desktop-data";
import { ShellStore } from "./store";

// The bundled engine inherits this mask; its new session entries must pass the
// same owner/non-writable checks on the next launch. Preserve stricter masks.
if (process.platform !== "win32") process.umask(process.umask() | 0o022);

app.setName("Sqwidix");
if (process.platform === "win32") app.setAppUserModelId("com.drakuru.sqwidix");

const primaryInstance = app.requestSingleInstanceLock();
if (!primaryInstance) app.quit();

function ownerApiBase(dataDir: string): string {
  const fromEnv = desktopEnv("OWNER_API_BASE");
  if (fromEnv) return fromEnv;
  const cfg = join(dataDir, "owner.json");
  if (existsSync(cfg)) {
    try {
      const parsed = JSON.parse(readFileSync(cfg, "utf8")) as { ownerApiBase?: unknown };
      if (typeof parsed.ownerApiBase === "string" && parsed.ownerApiBase.startsWith("https://")) {
        return parsed.ownerApiBase;
      }
    } catch {
      // Ignore malformed config; doctor will report it.
    }
  }
  return "https://drakuru.com";
}

function findCli(): string | undefined {
  const bundled = join(process.resourcesPath, "sqwidix-engine", "sqwidix");
  const usable = (candidate: string, packaged = false) => {
    try {
      if (!isAbsolute(candidate) || !lstatSync(candidate).isFile()) return undefined;
      const path = realpathSync(candidate);
      if (packaged && dirname(path) !== join(realpathSync(process.resourcesPath), "sqwidix-engine")) return undefined;
      accessSync(path, constants.X_OK);
      return path;
    } catch { return undefined; }
  };
  if (app.isPackaged) return usable(bundled, true);
  const override = desktopEnv("CLI");
  if (override) return usable(override);
  return ["sqwidix", "harness"].map(exe => usable(resolve(__dirname, "../../../harness/.venv/bin", exe))).find(Boolean);
}

let mainWindow: BrowserWindow | null = null;
const trustedWindows = new Set<BrowserWindow>();
const rpcWindow = new AsyncLocalStorage<BrowserWindow>();
let bridge: LocalFolderBridge | null = null;
let quitting = false;
let quitRequested = false;
let shutdownComplete = false;

const rendererHtmlPath = resolve(__dirname, "../renderer/index.html");
const expectedRendererUrl = pathToFileURL(rendererHtmlPath).toString();
const devRendererUrl = !app.isPackaged ? desktopEnv("DEV_URL") : undefined;
const withoutQueryOrHash = (url: string) => url.split(/[?#]/, 1)[0];

function isAllowedSenderUrl(rawUrl: string): boolean {
  const base = withoutQueryOrHash(rawUrl);
  if (base === expectedRendererUrl) return true;
  if (devRendererUrl) {
    try {
      return base === withoutQueryOrHash(new URL(devRendererUrl).href);
    } catch { /* Not a valid development URL. */ }
  }
  return false;
}

function isLiveTrustedWindow(win: BrowserWindow | null | undefined): win is BrowserWindow {
  return Boolean(win && trustedWindows.has(win) && !win.isDestroyed() && !win.webContents.isDestroyed());
}

function lifecycleWindow(): BrowserWindow | null {
  if (isLiveTrustedWindow(mainWindow)) return mainWindow;
  return [...trustedWindows].find(isLiveTrustedWindow) ?? null;
}

function liveWindow(): BrowserWindow | null {
  const owner = rpcWindow.getStore();
  return owner ? isLiveTrustedWindow(owner) ? owner : null : lifecycleWindow();
}

function leaveWithUnsentDraft(win: BrowserWindow): boolean {
  if (win.isDestroyed() || win.webContents.isDestroyed()) return false;
  const buttons = ["Stay", "Leave"];
  try {
    const choice = dialog.showMessageBoxSync(win, {
      type: "question",
      buttons,
      defaultId: 0,
      cancelId: 0,
      title: "Unsaved draft",
      message: "Leave with an unsent draft?",
      detail: "Your unsent draft will be lost if you leave. Choose Stay to keep this window and your draft.",
    });
    return buttons[choice] === "Leave";
  } catch {
    // Fail safe: if the native prompt cannot be shown, keep the window and draft.
    return false;
  }
}

async function pickPath(options: OpenDialogOptions): Promise<string | null> {
  const parent = liveWindow();
  if (quitting || !parent) return null;
  const result = await dialog.showOpenDialog(parent, options);
  return quitting || parent !== liveWindow() || result.canceled ? null : result.filePaths[0] ?? null;
}

// Electron's OS message boxes have no password input. Use a separate trusted, sandboxed
// modal, with no preload or IPC bridge. Never put the input value in its URL or the app renderer.
const unlockPage = `<!doctype html><html lang="en"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; form-action 'none'">
<title>Unlock owner access</title><style>
body { font: 15px system-ui, sans-serif; margin: 24px; color: #e6edf4; background: #111822; }
label,input { display: block; } input { box-sizing: border-box; width: 100%; margin: 9px 0 16px; padding: 8px; }
button { margin-right: 8px; padding: 6px 12px; }
</style><form><label for="password">Owner password</label>
<input id="password" type="password" maxlength="1024" autocomplete="off" required autofocus>
<button type="submit">Unlock</button><button type="button" id="cancel">Cancel</button></form>
<script>
let resolveUnlock;
window.unlockResult = new Promise(resolve => { resolveUnlock = resolve; });
const field = document.getElementById('password');
const finish = value => { field.value = ''; resolveUnlock(value); };
document.querySelector('form').addEventListener('submit', event => {
  event.preventDefault();
  finish(field.value);
});
const cancel = () => finish(null);
document.getElementById('cancel').addEventListener('click', cancel);
window.addEventListener('keydown', event => { if (event.key === 'Escape') cancel(); });
</script></html>`;

let unlockTask: Promise<string | null> | undefined;
let unlockWindow: BrowserWindow | undefined;
function requestNativeUnlock(): Promise<string | null> {
  const parent = liveWindow();
  if (quitting || !parent) return Promise.resolve(null);
  if (unlockTask) return unlockTask;
  const win = new BrowserWindow({
    parent, modal: true, show: false, width: 420, height: 220, resizable: false,
    title: "Unlock owner access", autoHideMenuBar: true, backgroundColor: "#111822",
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, devTools: false },
  });
  unlockWindow = win;
  const contents = win.webContents;
  contents.setWindowOpenHandler(() => ({ action: "deny" }));
  contents.on("will-navigate", (event) => event.preventDefault());
  contents.on("will-attach-webview", (event) => event.preventDefault());
  unlockTask = new Promise<string | null>((resolveResult) => {
    let finished = false;
    const finish = (value: string | null) => {
      if (finished) return;
      finished = true;
      resolveResult(value);
      if (!win.isDestroyed()) win.destroy();
    };
    win.once("closed", () => finish(null));
    contents.once("render-process-gone", () => finish(null));
    void (async () => {
      try {
        await win.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(unlockPage)}`);
        if (quitting || win.isDestroyed() || contents.isDestroyed()) { finish(null); return; }
        win.show();
        const value: unknown = await contents.executeJavaScript("window.unlockResult");
        finish(!quitting && !win.isDestroyed() && parent === liveWindow() && typeof value === "string" ? value : null);
      } catch { finish(null); }
    })();
  }).finally(() => {
    unlockTask = undefined;
    unlockWindow = undefined;
  });
  return unlockTask;
}

function createWindow(): void {
  const win = new BrowserWindow({
    width: 1260,
    height: 820,
    minWidth: 920,
    minHeight: 620,
    title: "Sqwidix",
    backgroundColor: "#0c0f15",
    webPreferences: {
      preload: resolve(__dirname, "../preload/index.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
    },
  });

  mainWindow = win;
  trustedWindows.add(win);
  win.on("focus", () => { mainWindow = win; });
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith("https://")) void shell.openExternal(url).catch(() => {});
    return { action: "deny" };
  });

  win.webContents.on("will-navigate", (event, url) => {
    if (!isAllowedSenderUrl(url)) event.preventDefault();
  });
  win.webContents.on("will-redirect", (event, url) => {
    if (!isAllowedSenderUrl(url)) event.preventDefault();
  });
  win.webContents.on("will-attach-webview", (event) => event.preventDefault());
  win.webContents.on("will-prevent-unload", (event) => {
    if (leaveWithUnsentDraft(win)) event.preventDefault();
    else quitRequested = false;
  });

  const load = devRendererUrl ? win.loadURL(devRendererUrl) : win.loadFile(rendererHtmlPath);
  void load.catch(() => {});
  win.on("closed", () => {
    trustedWindows.delete(win);
    if (mainWindow === win) mainWindow = [...trustedWindows].find(candidate => !candidate.isDestroyed()) ?? null;
    if (trustedWindows.size === 0) {
      bridge?.clearPassword();
      bridge?.clearModelKeySelection();
    }
    if (quitRequested) {
      const next = [...trustedWindows].find(candidate => !candidate.isDestroyed());
      if (next) next.close();
      else {
        quitRequested = false;
        beginBridgeShutdown();
      }
    } else setImmediate(quitWhenIdle);
  });
}

function quitWhenIdle(): void {
  if (lifecycleWindow() || quitting || shutdownComplete || bridge?.hasBackgroundWork()) return;
  if (process.platform !== "darwin") app.quit();
}

function showMainWindow(): void {
  if (quitting || shutdownComplete) return;
  const win = lifecycleWindow();
  if (win) {
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
  } else createWindow();
}

app.on("second-instance", () => { if (app.isReady()) showMainWindow(); });

function shutdownBridge(bridge: LocalFolderBridge): Promise<void> {
  return bridge.shutdown({ timeoutMs: 7000 });
}

function beginBridgeShutdown(): void {
  if (quitting || shutdownComplete) return;
  const activeBridge = bridge;
  if (!activeBridge) return;
  quitting = true;
  quitRequested = false;
  if (unlockWindow && !unlockWindow.isDestroyed()) unlockWindow.destroy();
  void shutdownBridge(activeBridge).then(() => {
    shutdownComplete = true;
    app.quit();
  }, () => {
    // Do not report a failed cleanup as a clean exit.
    app.exit(1);
  });
}

if (primaryInstance) app.whenReady().then(() => {
  if (["no-sandbox", "disable-sandbox", "disable-namespace-sandbox"].some(flag => app.commandLine.hasSwitch(flag)) || process.env.ELECTRON_DISABLE_SANDBOX === "1") {
    process.stderr.write("Sqwidix refuses to start without the renderer sandbox.\n");
    app.exit(1);
    return;
  }
  const cli = findCli();
  if (!cli) {
    dialog.showErrorBox("Sqwidix engine unavailable", "Reinstall Sqwidix to restore its bundled engine. For source builds, configure an absolute path to the development engine.");
    app.exit(1);
    return;
  }
  let dataDir: string;
  try {
    dataDir = resolveDesktopDataDir(app.getPath("userData"), !app.commandLine.hasSwitch("user-data-dir"));
  } catch {
    dialog.showErrorBox("Sqwidix could not open its data", "Check the ownership, permissions, and links in the desktop data directory. No data was moved.");
    app.exit(1);
    return;
  }
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    { label: "File", submenu: [
      { label: "New window", accelerator: "CmdOrCtrl+Shift+N", click: () => {
        if (!quitting && !quitRequested && !shutdownComplete) createWindow();
      } },
      { type: "separator" },
      { role: "close" },
      { role: "quit" },
    ] },
  ]));
  const store = new ShellStore(join(dataDir, "shell.json"));
  const sshDir = join(app.getPath("home"), ".ssh");
  const keyFile = join(sshDir, "harness_ed25519");
  const knownHosts = join(sshDir, "known_hosts");

  bridge = new LocalFolderBridge({
    cli,
    sessionDir: join(dataDir, "sessions"),
    ownerApiBase: ownerApiBase(dataDir),
    store,
    keyFile: existsSync(keyFile) ? keyFile : undefined,
    knownHosts: existsSync(knownHosts) ? knownHosts : undefined,
    version: app.getVersion(),
    onIdle: () => setImmediate(quitWhenIdle),
    picker: {
      selectDirectory: () => pickPath({ title: "Выберите рабочую папку проекта", properties: ["openDirectory"] }),
      selectModelKeyFile: () => pickPath({ title: "Choose a model API key file (0600)", properties: ["openFile", "noResolveAliases"] }),
      selectPresetArchive: () => pickPath({
        title: "Choose a preset archive (.tar.gz, .tgz, .tar)",
        properties: ["openFile", "noResolveAliases"],
        filters: [{ name: "Preset archives", extensions: ["tar", "gz", "tgz"] }],
      }),
    },
    unlockPrompt: requestNativeUnlock,
    confirm: async ({ op, folderPath, summary }) => {
      const parent = liveWindow();
      if (quitting || !parent) return false;
      const res = await dialog.showMessageBox(parent, {
        type: "question",
        buttons: ["Cancel", "Allow once"],
        defaultId: 0,
        cancelId: 0,
        title: "Confirm action",
        message: summary,
        detail: `${op}${folderPath ? `\nFolder: ${folderPath}` : ""}`,
      });
      return !quitting && parent === liveWindow() && res.response === 1;
    },
    emit: (event) => {
      for (const win of trustedWindows) {
        if (!win.isDestroyed() && !win.webContents.isDestroyed()) win.webContents.send(EVENT_CHANNEL, event);
      }
      if (trustedWindows.size === 0) setImmediate(quitWhenIdle);
    },
  });

  ipcMain.handle(RPC_CHANNEL, (event, request: unknown) => {
    const win = [...trustedWindows].find(candidate => !candidate.isDestroyed() && !candidate.webContents.isDestroyed() && candidate.webContents.id === event.sender.id);
    if (!win || !bridge) {
      return {
        ok: false,
        error: { category: "forbidden", code: "forbidden", message: "unauthorized sender", exitCode: null },
      };
    }
    const frame = event.senderFrame;
    if (!frame || frame !== win.webContents.mainFrame || !isAllowedSenderUrl(frame.url)) {
      return {
        ok: false,
        error: { category: "forbidden", code: "forbidden", message: "invalid sender frame", exitCode: null },
      };
    }
    return rpcWindow.run(win, () => bridge!.rpc(request));
  });

  createWindow();
  app.on("activate", showMainWindow);
});

app.on("before-quit", (event) => {
  if (shutdownComplete || !bridge) return;
  event.preventDefault();
  if (quitting) return; // Repeated quit requests must also wait for child close.
  if (unlockWindow && !unlockWindow.isDestroyed()) unlockWindow.destroy();
  const win = lifecycleWindow();
  if (!win) {
    beginBridgeShutdown();
    return;
  }
  // Close the window first so beforeunload / will-prevent-unload can ask Leave or Stay before
  // any bridge teardown. Only a closed window starts shutdown; Stay leaves the bridge alive.
  quitRequested = true;
  win.close();
});

app.on("window-all-closed", quitWhenIdle);
