// Electron main process. The BrowserWindow is sandboxed: contextIsolation ON, nodeIntegration OFF,
// no remote module, navigation to external origins refused. Only the preload bridge is exposed to the renderer.
import { app, BrowserWindow, dialog, ipcMain, shell } from "electron";
import { join } from "node:path";
import { EVENT_CHANNEL, RPC_CHANNEL } from "../shared/ipc";
import { LocalFolderBridge } from "./bridge";
import { ShellStore } from "./store";

const CONFIG_DIR = join(app.getPath("userData"), "harness-desktop");
const SESSION_DIR = join(CONFIG_DIR, "sessions");
const CLI = process.env.HARNESS_CLI ?? "/usr/local/bin/harness";
const OWNER_API_BASE = process.env.HARNESS_OWNER_API_BASE ?? "https://drakuru.com";

let bridge: LocalFolderBridge | null = null;

function createWindow(): BrowserWindow {
  const win = new BrowserWindow({
    width: 1440,
    height: 900,
    title: "Harness Desktop — Workspace",
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      preload: join(__dirname, "../preload/index.cjs"),
    },
  });
  win.loadFile(join(__dirname, "../renderer/index.html"));
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https:\/\//.test(url)) void shell.openExternal(url);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, url) => {
    if (!url.startsWith("file://")) event.preventDefault();
  });
  return win;
}

export function bootstrap(): void {
  const store = new ShellStore(join(CONFIG_DIR, "shell.json"));
  bridge = new LocalFolderBridge({
    cli: CLI,
    sessionDir: SESSION_DIR,
    ownerApiBase: OWNER_API_BASE,
    store,
    picker: {
      async selectDirectory() {
        const result = await dialog.showOpenDialog({ properties: ["openDirectory", "createDirectory"] });
        return result.canceled || result.filePaths.length === 0 ? null : result.filePaths[0]!;
      },
    },
    keyFile: process.env.HARNESS_KEY_FILE,
    knownHosts: process.env.HARNESS_KNOWN_HOSTS,
    emit: (event) => {
      for (const win of BrowserWindow.getAllWindows()) {
        if (!win.isDestroyed()) win.webContents.send(EVENT_CHANNEL, event);
      }
    },
  });

  ipcMain.handle(RPC_CHANNEL, (_event, raw: unknown) => bridge!.rpc(raw));

  app.whenReady().then(() => {
    createWindow();
    app.on("activate", () => {
      if (BrowserWindow.getAllWindows().length === 0) createWindow();
    });
  });
  app.on("window-all-closed", () => {
    if (process.platform !== "darwin") app.quit();
  });
}

if (require.main === module) bootstrap();
