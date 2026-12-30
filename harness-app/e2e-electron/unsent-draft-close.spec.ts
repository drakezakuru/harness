import { expect, test, type Page } from "@playwright/test";
import type { ChildProcess } from "node:child_process";
import { existsSync } from "node:fs";
import { readFile, rm } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import {
  FIRST_FIVE_DIAGNOSTICS_SCHEMA,
  FIRST_FIVE_NATIVE_SCHEMA,
  FIRST_FIVE_WORKSPACE_PROOF_SCHEMA,
  launchTrustedFirstFiveNative,
  type FirstFiveNative,
} from "./support/first-five-launch";

/*
 * Native Electron regression for closing a window with an unsent draft.
 * The renderer installs beforeunload (useBeforeLeave); main must show a parented Leave/Stay
 * prompt on will-prevent-unload, allow unload only on Leave, and let before-quit defer
 * bridge shutdown until the user decides. Real main, sandboxed preload and production
 * renderer run from the shared first-five private profile launcher.
 */

const appDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const UNSENT_DRAFT = "Unsent local draft: keep this line on Stay";

type UnloadDialogRecord = {
  type: string | null;
  buttons: string[];
  defaultId: number | null;
  cancelId: number | null;
  title: string | null;
  message: string | null;
  detail: string | null;
  parentProvided: boolean;
  parentWindowId: number | null;
  parentDestroyed: boolean | null;
  windowCount: number;
  requested: string;
  response: number;
  responseLabel: string | null;
};

type MainDialogState = {
  calls: UnloadDialogRecord[];
  responses: string[];
  fallback: string;
  original: unknown;
};

const editor = (page: Page) => page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });

async function waitForExit(
  child: ChildProcess,
  timeoutMs: number,
): Promise<{ code: number | null; signal: NodeJS.Signals | null } | "timeout"> {
  if (child.exitCode !== null || child.signalCode !== null) {
    return { code: child.exitCode, signal: child.signalCode };
  }
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      new Promise<{ code: number | null; signal: NodeJS.Signals | null }>((resolveExit) => {
        child.once("exit", (code, signal) => resolveExit({ code, signal }));
      }),
      new Promise<"timeout">((resolveTimeout) => {
        timer = setTimeout(() => resolveTimeout("timeout"), timeoutMs);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

test("Electron native close: Stay keeps unsent draft and live bridge, Leave closes and quits cleanly", async () => {
  test.setTimeout(120_000);
  test.info().annotations.push({
    type: "runtime-target",
    description: "Native Electron BrowserWindow (playwright.electron.config.ts): real main, sandboxed preload and production renderer with a temporary profile",
  });
  const native: FirstFiveNative = await launchTrustedFirstFiveNative({ appDirectory: appDir });
  const root = native.root;
  const recordPath = join(root, "unload-close-dialogs.jsonl");
  const child = native.app.process();
  let primaryFailure: unknown;
  try {
    const { app, page } = native;
    const message = editor(page);
    await expect(message).toBeVisible({ timeout: 15_000 });
    expect(native.schema, "shared first-five native fixture schema").toBe(FIRST_FIVE_NATIVE_SCHEMA);
    expect(native.harnessApp, "first-party Electron application handle").toBe(app);
    expect(native.page, "real production renderer page").toBe(page);

    const diagnostics = native.diagnostics();
    expect(diagnostics.schema, "first-five native diagnostics schema").toBe(FIRST_FIVE_DIAGNOSTICS_SCHEMA);
    expect(diagnostics.launched, "real Electron app was launched").toBe(true);
    expect(diagnostics.app, "measured native launch and bridge proof").toMatchObject({
      userDataInsideRoot: true,
      dialogInstalledBeforeWindow: true,
      firstWindowObserved: true,
      domContentLoaded: true,
      bridgeReady: true,
      eventRecorderInstalled: true,
      loaderFlag: "-r",
      loaderVerified: true,
      entryVerified: true,
      executableVerified: true,
      chromiumSandbox: true,
    });
    expect(diagnostics.workspace.schema, "workspace proof schema").toBe(FIRST_FIVE_WORKSPACE_PROOF_SCHEMA);
    expect(diagnostics.workspace, "measured private project/profile proof").toMatchObject({
      rootPrivate: true,
      profilePrivate: true,
      workspaceCanonical: true,
      workspacePrivate: true,
      observed: true,
    });
    const trust = native.trust;
    expect(trust, "real CLI trust proof").not.toBeNull();
    expect(trust?.verified, "private workspace trust verified").toBe(true);
    expect(native.binding?.verified, "real folder binding proof verified").toBe(true);

    // Preload sandbox and bridge boundaries stay intact; no Node globals or new IPC surface.
    const renderer = await page.evaluate(() => {
      const api = (window as Window & { harnessDesktop?: { rpc?: unknown; onEvent?: unknown } }).harnessDesktop;
      return {
        protocol: location.protocol,
        bridgeReady: typeof api?.rpc === "function" && typeof api?.onEvent === "function",
        nodeGlobalsHidden: !Reflect.has(globalThis, "require") && !Reflect.has(globalThis, "process"),
        userAgent: navigator.userAgent,
      };
    });
    expect(renderer.protocol, "real Electron renderer is loaded through file://").toBe("file:");
    expect(renderer.bridgeReady, "sandboxed preload bridge is available").toBe(true);
    expect(renderer.nodeGlobalsHidden, "renderer has no Node globals").toBe(true);
    expect(renderer.userAgent, "renderer reports the actual Electron runtime").toMatch(/Electron\/\d+\.\d+\.\d+/);

    const mainWindowId = await app.evaluate(({ BrowserWindow }) => {
      const win = BrowserWindow.getAllWindows().find((candidate) => !candidate.isDestroyed());
      return win?.id ?? null;
    });
    expect(mainWindowId, "main BrowserWindow id").toEqual(expect.any(Number));

    await page.evaluate(() => {
      const api = (window as Window & { harnessDesktop?: { onEvent?: (listener: (event: { kind?: string; reason?: string }) => void) => unknown } }).harnessDesktop;
      if (!api || typeof api.onEvent !== "function") throw new Error("harnessDesktop.onEvent is unavailable");
      const shutdowns: string[] = [];
      Object.assign(window, { __sqwidixUnsentCloseShutdowns: shutdowns });
      api.onEvent((event) => {
        if (event.kind === "shutdown") shutdowns.push(String(event.reason ?? ""));
      });
    });

    // Replace only the native Leave/Stay answer with a bounded synchronous stub; renderer, preload,
    // window close, will-prevent-unload and before-quit stay real.
    await app.evaluate(({ dialog, BrowserWindow }, paths) => {
      const d = dialog as unknown as Record<string, unknown>;
      const state: MainDialogState = { calls: [], responses: [], fallback: "Stay", original: d.showMessageBoxSync };
      (globalThis as unknown as { __sqwidixUnsentDraftClose?: MainDialogState }).__sqwidixUnsentDraftClose = state;
      d.showMessageBoxSync = (...args: unknown[]) => {
        const options = (args.length > 1 && args[1] && typeof args[1] === "object" ? args[1] : {}) as Record<string, unknown>;
        const parent = args.length > 1 && args[0] && typeof args[0] === "object" ? args[0] as Record<string, unknown> : undefined;
        let parentProvided = false;
        let parentWindowId: number | null = null;
        let parentDestroyed: boolean | null = null;
        if (parent && typeof parent["id"] === "number" && typeof parent["isDestroyed"] === "function" && typeof parent["webContents"] === "object") {
          parentProvided = true;
          parentWindowId = parent["id"] as number;
          try { parentDestroyed = (parent as unknown as { isDestroyed: () => boolean }).isDestroyed(); } catch { parentDestroyed = null; }
        }
        const buttons = Array.isArray(options["buttons"])
          ? options["buttons"].filter((label): label is string => typeof label === "string")
          : [];
        const requested = state.responses.shift() ?? state.fallback;
        const buttonIndex = buttons.indexOf(requested);
        const cancelId = typeof options["cancelId"] === "number" ? options["cancelId"] : 0;
        const response = buttonIndex >= 0 ? buttonIndex : cancelId;
        const record: UnloadDialogRecord = {
          type: typeof options["type"] === "string" ? options["type"] : null,
          buttons,
          defaultId: typeof options["defaultId"] === "number" ? options["defaultId"] : null,
          cancelId: typeof options["cancelId"] === "number" ? options["cancelId"] : null,
          title: typeof options["title"] === "string" ? options["title"] : null,
          message: typeof options["message"] === "string" ? options["message"] : null,
          detail: typeof options["detail"] === "string" ? options["detail"] : null,
          parentProvided,
          parentWindowId,
          parentDestroyed,
          windowCount: BrowserWindow.getAllWindows().filter((win) => !win.isDestroyed()).length,
          requested,
          response,
          responseLabel: typeof buttons[response] === "string" ? buttons[response] : null,
        };
        state.calls.push(record);
        try {
          const proc = process as unknown as {
            getBuiltinModule?: (id: string) => {
              appendFileSync?: (path: string, data: string, options: { encoding: "utf8"; mode: number; flag: "a" }) => void;
            };
          };
          proc.getBuiltinModule?.("fs")?.appendFileSync?.(paths.recordPath, `${JSON.stringify(record)}\n`, {
            encoding: "utf8", mode: 0o600, flag: "a",
          });
        } catch {
          // In-memory state still holds the bounded dialog records while Electron is alive.
        }
        return response;
      };
    }, { recordPath });

    const readDialogRecords = async (): Promise<UnloadDialogRecord[]> => {
      const text = await readFile(recordPath, "utf8").catch((error: unknown) => {
        if ((error as { code?: unknown }).code === "ENOENT") return "";
        throw error;
      });
      return text.split("\n").filter((line) => line.trim().length > 0).map((line) => JSON.parse(line) as UnloadDialogRecord);
    };

    const waitForDialogCount = async (expected: number): Promise<UnloadDialogRecord[]> => {
      await expect.poll(async () => (await readDialogRecords()).length, {
        timeout: 8_000,
        message: `waiting for ${expected} native Leave/Stay prompt(s)`,
      }).toBe(expected);
      return readDialogRecords();
    };

    const queueChoice = async (choice: "Stay" | "Leave"): Promise<void> => {
      const queued = await app.evaluate((_electron, value) => {
        const state = (globalThis as unknown as { __sqwidixUnsentDraftClose?: MainDialogState }).__sqwidixUnsentDraftClose;
        if (!state) return false;
        state.responses.push(value);
        return true;
      }, choice);
      expect(queued, "native Leave/Stay dialog controller is installed").toBe(true);
    };

    const expectUnloadPrompt = (
      record: UnloadDialogRecord | undefined,
      requested: "Stay" | "Leave",
      response: number,
      what: string,
    ): void => {
      expect(record, `${what}: native unload prompt recorded`).toBeDefined();
      if (!record) throw new Error(`${what}: missing unload dialog record`);
      expect(record, `${what}: prompt shape and parent`).toMatchObject({
        type: "question",
        buttons: ["Stay", "Leave"],
        defaultId: 0,
        cancelId: 0,
        parentProvided: true,
        parentWindowId: mainWindowId,
        parentDestroyed: false,
        windowCount: 1,
        requested,
        response,
        responseLabel: requested,
      });
      expect(record.title, `${what}: bounded title`).toBe("Unsaved draft");
      expect(record.message, `${what}: bounded message`).toBe("Leave with an unsent draft?");
      expect(record.detail, `${what}: bounded detail`).toContain("Stay");
      for (const field of [record.title, record.message, record.detail]) {
        expect((field ?? "").length, `${what}: prompt text is nonempty and bounded`).toBeGreaterThan(0);
        expect((field ?? "").length, `${what}: prompt text is nonempty and bounded`).toBeLessThanOrEqual(400);
      }
      expect(JSON.stringify(record), `${what}: unsent draft text is not copied into the native prompt`).not.toContain(UNSENT_DRAFT);
    };

    const folderList = async () => page.evaluate(async () => {
      const api = (window as Window & { harnessDesktop: { rpc: (request: unknown) => Promise<unknown> } }).harnessDesktop;
      return (await api.rpc({ type: "folder.list" })) as Record<string, unknown>;
    });
    const shutdownEvents = async () => page.evaluate(() => {
      const recorded = (window as unknown as { __sqwidixUnsentCloseShutdowns?: unknown }).__sqwidixUnsentCloseShutdowns;
      return Array.isArray(recorded) ? [...recorded] : [];
    });
    const liveWindowCount = () => app.evaluate(({ BrowserWindow }) =>
      BrowserWindow.getAllWindows().filter((win) => !win.isDestroyed()).length,
    );

    expect(await folderList(), "bridge is alive before closing").toMatchObject({ ok: true });

    await message.fill(UNSENT_DRAFT);
    await expect(message).toHaveValue(UNSENT_DRAFT);
    await expect.poll(() => page.evaluate(() => {
      const attempt = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(attempt);
      return attempt.defaultPrevented;
    }), { message: "renderer beforeunload guard is installed for the nonempty draft" }).toBe(true);

    // 1. Native window close -> Stay keeps the window and the nonempty draft.
    await queueChoice("Stay");
    await app.evaluate(({ BrowserWindow }) => {
      const win = BrowserWindow.getAllWindows().find((candidate) => !candidate.isDestroyed());
      if (!win) throw new Error("main BrowserWindow is unavailable");
      win.close();
    });
    const afterCloseStay = await waitForDialogCount(1);
    expectUnloadPrompt(afterCloseStay[0], "Stay", 0, "window close Stay");
    await expect.poll(liveWindowCount, { message: "Stay keeps the BrowserWindow alive" }).toBe(1);
    await expect(message, "Stay preserves the nonempty draft").toHaveValue(UNSENT_DRAFT);
    expect(await shutdownEvents(), "a plain window-close Stay never shuts the bridge down").toEqual([]);
    expect(await folderList(), "bridge still serves RPC after window-close Stay").toMatchObject({ ok: true });

    // 2. App quit with unsent draft -> decision happens before any bridge teardown. Stay keeps
    //    both the window/draft and a live bridge (no bridge_closing, no shutdown event).
    await queueChoice("Stay");
    await app.evaluate(({ app: electronApp }) => { electronApp.quit(); });
    const afterQuitStay = await waitForDialogCount(2);
    expectUnloadPrompt(afterQuitStay[1], "Stay", 0, "before-quit Stay");
    await expect.poll(liveWindowCount, { message: "before-quit Stay keeps the BrowserWindow alive" }).toBe(1);
    await expect(message, "before-quit Stay preserves the nonempty draft").toHaveValue(UNSENT_DRAFT);
    expect(await folderList(), "before-quit Stay leaves the bridge open and serving RPC").toMatchObject({ ok: true });
    expect(await shutdownEvents(), "before-quit Stay does not emit bridge shutdown").toEqual([]);

    // 3. App quit again -> Leave allows unload, closes the window, completes bridge shutdown and
    //    exits cleanly within the bounded deadline.
    await expect(message).toHaveValue(UNSENT_DRAFT);
    const exitPromise = waitForExit(child, 12_000);
    await queueChoice("Leave");
    await app.evaluate(({ app: electronApp }) => { electronApp.quit(); }).catch(() => undefined);
    const exitOutcome = await exitPromise;
    expect(exitOutcome, "Electron exits within the bounded deadline after Leave").not.toBe("timeout");
    expect(exitOutcome, "Leave ends with a clean app exit").toEqual({ code: 0, signal: null });
    const finalRecords = await readDialogRecords();
    expect(finalRecords, "Stay, Stay, Leave prompts were shown in order").toHaveLength(3);
    expectUnloadPrompt(finalRecords[2], "Leave", 1, "before-quit Leave");

    // The bounded fixture removes its private temporary root after the application exited.
    await rm(root, { recursive: true, force: true, maxRetries: 2 });
    expect(existsSync(root), "temporary private profile removed after clean quit").toBe(false);
  } catch (error) {
    primaryFailure = error;
  } finally {
    try {
      if (child.exitCode === null && child.signalCode === null) {
        await native.app.evaluate((_electron, value) => {
          const state = (globalThis as unknown as { __sqwidixUnsentDraftClose?: MainDialogState }).__sqwidixUnsentDraftClose;
          if (state) {
            state.responses = [];
            state.fallback = value;
          }
        }, "Leave").catch(() => undefined);
        await native.cleanup().catch(() => undefined);
      }
    } finally {
      await rm(root, { recursive: true, force: true, maxRetries: 2 }).catch(() => undefined);
    }
  }
  if (primaryFailure) throw primaryFailure;
});
