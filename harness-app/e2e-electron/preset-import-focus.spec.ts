import { expect, test } from "@playwright/test";
import { mkdir, writeFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { messages } from "../src/renderer/i18n/messages";
import {
  FIRST_FIVE_CLEANUP_SCHEMA,
  FIRST_FIVE_DIAGNOSTICS_SCHEMA,
  FIRST_FIVE_NATIVE_SCHEMA,
  FIRST_FIVE_TRUST_SCHEMA,
  FIRST_FIVE_WORKSPACE_PROOF_SCHEMA,
  launchTrustedFirstFiveNative,
  type FirstFiveCleanupReport,
} from "./support/first-five-launch";

/*
 * Native Electron regression for the settings → presets archive import dialog.
 * Uses the real Sqwidix Electron main process, sandboxed preload bridge and production renderer
 * from a temporary isolated profile via the shared trusted first-five launcher.
 */

const appDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const L = (key: keyof typeof messages) => messages[key].en;

test("Electron preset import dialog is a real modal with contained Tab, import-only Escape and focus restore", async () => {
  test.setTimeout(120_000);
  test.info().annotations.push({
    type: "runtime-target",
    description: "Native Electron BrowserWindow (playwright.electron.config.ts): real main, sandboxed preload and production renderer with a temporary profile",
  });
  const native = await launchTrustedFirstFiveNative({ appDirectory: appDir });
  let primaryFailure: unknown;
  let cleanupReport: FirstFiveCleanupReport | undefined;
  try {
    const { page } = native;
    expect(native.schema, "shared first-five native fixture schema").toBe(FIRST_FIVE_NATIVE_SCHEMA);
    expect(native.harnessApp, "first-party Electron application handle").toBe(native.app);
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
    expect(diagnostics.workspace, "measured private project, git and CLI proof").toMatchObject({
      observed: true,
      profilePrivate: true,
      workspacePrivate: true,
      workspaceCanonical: true,
      gitInitialized: true,
      gitWorkTreeVerified: true,
      cliExecutableVerified: true,
      cliWrapperVerified: true,
      pythonExecutableVerified: true,
    });
    const trust = native.trust;
    expect(trust, "real CLI trust verification proof").not.toBeNull();
    expect(trust?.schema, "trust proof schema").toBe(FIRST_FIVE_TRUST_SCHEMA);
    expect(trust?.verified, "trusted workspace proof verified").toBe(true);
    expect(native.binding?.verified, "real native folder binding proof verified").toBe(true);
    expect(native.folderId, "bound private project folder id").toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);

    const renderer = await page.evaluate(() => {
      const api = (window as Window & { harnessDesktop?: { rpc?: unknown } }).harnessDesktop;
      return {
        protocol: location.protocol,
        bridgeReady: typeof api?.rpc === "function",
        nodeGlobalsHidden: !Reflect.has(globalThis, "require") && !Reflect.has(globalThis, "process"),
        userAgent: navigator.userAgent,
      };
    });
    expect(renderer.protocol, "real Electron renderer is loaded through file://").toBe("file:");
    expect(renderer.bridgeReady, "sandboxed preload bridge is available").toBe(true);
    expect(renderer.nodeGlobalsHidden, "renderer has no Node globals").toBe(true);
    expect(renderer.userAgent, "renderer reports the actual Electron runtime").toMatch(/Electron\/\d+\.\d+\.\d+/);

    await expect(page.locator(".hc-composer-proj .hc-folder")).toHaveText(native.workspaceName);

    await page.keyboard.press("Control+Comma");
    const settings = page.getByRole("dialog", { name: L("settings.title"), exact: true });
    await expect(settings).toBeVisible();
    await settings.getByRole("tab", { name: L("settings.page.presets"), exact: true }).click();

    const trigger = settings.getByRole("button", { name: "Import…", exact: true });
    await expect(trigger).toBeVisible();
    await trigger.click();

    const importDialog = page.getByRole("dialog", { name: "Import preset from archive", exact: true });
    await expect(importDialog).toBeVisible();
    const chooseButton = importDialog.getByRole("button", { name: "Choose file…", exact: true });
    const closeButton = importDialog.getByRole("button", { name: "Close", exact: true });
    const cancelButton = importDialog.getByRole("button", { name: "Cancel", exact: true });
    const importButton = importDialog.getByRole("button", { name: "Import preset", exact: true });
    const trustBox = importDialog.getByRole("checkbox");

    // Native modal semantics and the existing .sx-modal CSS contract, not a styled div.
    const modalState = await importDialog.evaluate((element) => {
      const dialog = element as HTMLDialogElement;
      const settingsDialog = document.querySelector<HTMLDialogElement>("dialog[data-escape-owner='settings']");
      const rect = dialog.getBoundingClientRect();
      const style = window.getComputedStyle(dialog);
      return {
        isDialog: dialog instanceof HTMLDialogElement,
        open: dialog.open,
        modal: dialog.matches(":modal"),
        className: dialog.className,
        width: rect.width,
        height: rect.height,
        borderRadius: style.borderRadius,
        settingsOpen: settingsDialog?.open ?? false,
        focusInside: Boolean(document.activeElement && dialog.contains(document.activeElement)),
      };
    });
    expect(modalState.isDialog, "import dialog is a native HTMLDialogElement").toBe(true);
    expect(modalState.open, "native dialog is open").toBe(true);
    expect(modalState.modal, "native dialog participates in :modal top layer").toBe(true);
    expect(modalState.className, "existing .sx-modal contract is used").toContain("sx-modal");
    expect(modalState.width, "rendered modal width from .sx-modal CSS").toBeGreaterThan(200);
    expect(modalState.width, "rendered modal width from .sx-modal CSS").toBeLessThanOrEqual(520);
    expect(modalState.height, "rendered modal height").toBeGreaterThan(100);
    expect(modalState.borderRadius, ".sx-modal border radius is applied").toBe("16px");
    expect(modalState.settingsOpen, "Settings remains open beneath the import modal").toBe(true);
    expect(modalState.focusInside, "focus starts inside the import dialog").toBe(true);

    // Initial focus lands on the primary archive action; safety copy and trust controls stay intact.
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText(/Keys and tokens are never imported \(refs_only\)/)).toBeVisible();
    await expect(importDialog.getByText(/Maximum size: 20 MiB/)).toBeVisible();
    await expect(trustBox).not.toBeChecked();
    await expect(importButton).toBeDisabled();

    // Background Settings controls are truly inert under the native modal, not merely CSS-covered.
    const backgroundFocus = await page.evaluate(() => {
      const settingsDialog = document.querySelector<HTMLDialogElement>("dialog[data-escape-owner='settings']");
      const importDialogElement = document.querySelector<HTMLDialogElement>("dialog[data-escape-owner='import-preset-dialog']");
      const backgroundTarget = settingsDialog?.querySelector<HTMLElement>(".sx-back");
      const activeBefore = document.activeElement;
      backgroundTarget?.focus();
      return {
        targetFound: Boolean(backgroundTarget),
        activeMovedToBackground: Boolean(backgroundTarget && document.activeElement === backgroundTarget),
        activeStillInsideImport: Boolean(importDialogElement && document.activeElement && importDialogElement.contains(document.activeElement)),
        beforeInsideImport: Boolean(importDialogElement && activeBefore && importDialogElement.contains(activeBefore)),
      };
    });
    expect(backgroundFocus.targetFound, "background Settings control exists").toBe(true);
    expect(backgroundFocus.beforeInsideImport, "focus was inside import before the inert attempt").toBe(true);
    expect(backgroundFocus.activeMovedToBackground, "focus cannot move to the covered Settings background").toBe(false);
    expect(backgroundFocus.activeStillInsideImport, "focus remains in the import dialog after background focus attempt").toBe(true);

    // Tab and Shift+Tab stay contained; checkbox typing (Space) and disabled Import semantics work.
    await page.keyboard.press("Tab");
    await expect(trustBox).toBeFocused();
    await page.keyboard.press("Space");
    await expect(trustBox).toBeChecked();
    await page.keyboard.press("Tab");
    await expect(cancelButton).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(closeButton).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(cancelButton).toBeFocused();
    const contained = await page.evaluate(() => Boolean(document.activeElement?.closest("dialog[data-escape-owner='import-preset-dialog']")));
    expect(contained, "focus remains inside the import dialog after forward and reverse wrapping").toBe(true);

    // Escape closes ONLY the import dialog; Settings stays open and focus returns to the Import trigger.
    await page.keyboard.press("Escape");
    await expect(importDialog).toHaveCount(0);
    await expect(settings).toBeVisible();
    await expect(settings).toHaveAttribute("open", "");
    await expect(trigger).toBeFocused();
    const afterEscape = await page.evaluate(() => {
      const active = document.activeElement;
      const settingsDialog = document.querySelector<HTMLDialogElement>("dialog[data-escape-owner='settings']");
      return {
        activeConnected: active instanceof HTMLElement && active.isConnected,
        settingsOpen: settingsDialog?.open ?? false,
      };
    });
    expect(afterEscape.settingsOpen, "Settings native dialog remains open after import Escape").toBe(true);
    expect(afterEscape.activeConnected, "focus is on a connected element after import Escape").toBe(true);

    // Reopen: cancel resets transient trust state and ordinary Cancel does not leave detached focus.
    await trigger.click();
    await expect(importDialog).toBeVisible();
    await expect(chooseButton).toBeFocused();
    await expect(trustBox).not.toBeChecked();
    await cancelButton.click();
    await expect(importDialog).toHaveCount(0);
    await expect(settings).toBeVisible();
    await expect(trigger).toBeFocused();
    expect(await page.evaluate(() => Boolean(document.activeElement instanceof HTMLElement && document.activeElement.isConnected))).toBe(true);

    // Reopen: the native archive picker still cancels cleanly under the existing launcher, then close × restores focus.
    await trigger.click();
    await expect(importDialog).toBeVisible();
    await chooseButton.click();
    await expect(chooseButton).toBeEnabled();
    await expect(importDialog.getByText("No archive selected", { exact: true })).toBeVisible();
    await expect(importButton).toBeDisabled();
    await closeButton.click();
    await expect(importDialog).toHaveCount(0);
    await expect(settings).toBeVisible();
    await expect(trigger).toBeFocused();
    const finalFocus = await page.evaluate(() => ({
      connected: document.activeElement instanceof HTMLElement && document.activeElement.isConnected,
      inSettings: Boolean(document.activeElement?.closest("dialog[data-escape-owner='settings']")),
    }));
    expect(finalFocus.connected, "ordinary close leaves focus on a connected trigger").toBe(true);
    expect(finalFocus.inSettings, "trigger focus remains inside the still-open Settings dialog").toBe(true);

    // Re-pick safety: a fresh successful archive selection replaces the archive and clears trust carried from
    // the previous archive. A cancelled or failed pick leaves the old archive and old trust state unchanged.
    // Synthetic archives live only in the temporary private test root; no real profile, import or trust store is used.
    const archivesDir = join(native.root, "synthetic-preset-archives");
    const archiveA = join(archivesDir, "synthetic-a.tar.gz");
    const archiveB = join(archivesDir, "synthetic-b.tar.gz");
    const invalidArchive = join(archivesDir, "synthetic-bad.zip");
    await mkdir(archivesDir, { recursive: true, mode: 0o700 });
    await writeFile(archiveA, Buffer.alloc(1024, 0x41), { mode: 0o600 });
    await writeFile(archiveB, Buffer.alloc(3072, 0x42), { mode: 0o600 });
    await writeFile(invalidArchive, Buffer.from("not a preset archive"), { mode: 0o600 });

    // Deterministic deferred native picker: installed in the real Electron main process through app.evaluate.
    // The archive selection promise stays unresolved until the test releases it, so pending is proven at a
    // stable checkpoint without setTimeout/sleep racing. A second concurrent picker call is counted and rejected,
    // except for one explicit one-shot overlap permit used to start a new session while a stale picker is pending.
    await native.app.evaluate(({ dialog }, workspace) => {
      type PendingPicker = { resolve: (result: unknown) => void; reject: (error: Error) => void };
      type PickerController = {
        calls: number;
        inFlight: number;
        maxInFlight: number;
        reentrant: number;
        pending: Map<number, PendingPicker>;
        overlapPermit: boolean;
      };
      const state: PickerController = { calls: 0, inFlight: 0, maxInFlight: 0, reentrant: 0, pending: new Map(), overlapPermit: false };
      (globalThis as unknown as { __sqwidixPresetPicker?: PickerController }).__sqwidixPresetPicker = state;
      (dialog as unknown as Record<string, unknown>).showOpenDialog = (...args: unknown[]) => {
        const options = args.at(-1) as { properties?: string[] } | undefined;
        if (options?.properties?.includes("openDirectory")) {
          return Promise.resolve({ canceled: false, filePaths: [workspace] });
        }
        state.calls += 1;
        const call = state.calls;
        if (!state.overlapPermit && (state.pending.size > 0 || state.inFlight > 0)) {
          state.reentrant += 1;
          return Promise.reject(new Error("reentrant native preset archive picker call"));
        }
        state.overlapPermit = false;
        state.inFlight += 1;
        state.maxInFlight = Math.max(state.maxInFlight, state.inFlight);
        return new Promise((resolve, reject) => {
          const finish = (): boolean => {
            if (!state.pending.delete(call)) return false;
            state.inFlight -= 1;
            return true;
          };
          state.pending.set(call, {
            resolve: (result) => {
              if (!finish()) return;
              resolve(result);
            },
            reject: (error) => {
              if (!finish()) return;
              reject(error);
            },
          });
        });
      };
    }, native.workspace);

    // Deterministic deferred native confirmation: real main confirmation flow stays intact, but the
    // preset import owner prompt stays unresolved until released, proving stale confirmImport() settlement.
    await native.app.evaluate(({ dialog }) => {
      type PendingConfirm = { resolve: (accepted: boolean) => void };
      type ConfirmController = {
        calls: number;
        pending: Map<number, PendingConfirm>;
        original: (...args: unknown[]) => Promise<unknown>;
      };
      const d = dialog as unknown as Record<string, unknown>;
      const original = d.showMessageBox as (...args: unknown[]) => Promise<unknown>;
      const state: ConfirmController = { calls: 0, pending: new Map(), original };
      (globalThis as unknown as { __sqwidixPresetConfirm?: ConfirmController }).__sqwidixPresetConfirm = state;
      d.showMessageBox = (...args: unknown[]) => {
        const options = args.at(-1) as { detail?: string } | undefined;
        if (typeof options?.detail !== "string" || !options.detail.startsWith("presets.import")) {
          return original(...args);
        }
        state.calls += 1;
        const call = state.calls;
        return new Promise((resolve) => {
          state.pending.set(call, {
            resolve: (accepted) => {
              if (!state.pending.delete(call)) return;
              resolve({ response: accepted ? 1 : 0, checkboxChecked: false });
            },
          });
        });
      };
    });

    const readPicker = async () =>
      native.app.evaluate(() => {
        type PickerState = { calls: number; inFlight: number; maxInFlight: number; reentrant: number; pending: Map<number, unknown> };
        const state = (globalThis as unknown as { __sqwidixPresetPicker?: PickerState }).__sqwidixPresetPicker;
        return {
          calls: state?.calls ?? -1,
          inFlight: state?.inFlight ?? -1,
          maxInFlight: state?.maxInFlight ?? -1,
          reentrant: state?.reentrant ?? -1,
          pending: state ? state.pending.size > 0 : false,
        };
      });

    const waitForPickerState = async (
      expected: { calls: number; inFlight: number; maxInFlight: number; reentrant: number; pending: boolean },
      message: string,
    ) => {
      await expect.poll(() => readPicker(), { message }).toEqual(expected);
    };

    const waitForPendingPicker = async (expectedCalls: number) => {
      await expect.poll(
        () => native.app.evaluate(() => {
          const state = (globalThis as unknown as { __sqwidixPresetPicker?: { pending?: Map<number, unknown> } }).__sqwidixPresetPicker;
          return (state?.pending?.size ?? 0) > 0;
        }),
        { message: "native archive picker entered a real pending promise" },
      ).toBe(true);
      expect(await readPicker(), "stable pending checkpoint: exactly one unresolved native picker call").toEqual({
        calls: expectedCalls,
        inFlight: 1,
        maxInFlight: 1,
        reentrant: 0,
        pending: true,
      });
    };

    const releasePicker = async (
      release: { kind: "cancel" } | { kind: "file"; path: string },
      call: number | null = null,
    ) => {
      const released = await native.app.evaluate(async (_electron, input) => {
        const state = (globalThis as unknown as {
          __sqwidixPresetPicker?: { pending: Map<number, { resolve: (result: unknown) => void }> };
        }).__sqwidixPresetPicker;
        const pending = input.call === null
          ? state?.pending.values().next().value
          : state?.pending.get(input.call);
        if (!pending) return false;
        if (input.release.kind === "cancel") pending.resolve({ canceled: true, filePaths: [] });
        else pending.resolve({ canceled: false, filePaths: [input.release.path] });
        // Let the main-process continuation and IPC reply run before returning to the test.
        await new Promise<void>((resolve) => setImmediate(resolve));
        return true;
      }, { release, call });
      expect(
        released,
        call === null ? "native picker promise was still pending when released" : `native picker #${call} promise was still pending when released`,
      ).toBe(true);
    };

    const allowOneOverlappingPicker = async () => {
      const armed = await native.app.evaluate(() => {
        const state = (globalThis as unknown as { __sqwidixPresetPicker?: { overlapPermit: boolean } }).__sqwidixPresetPicker;
        if (!state) return false;
        state.overlapPermit = true;
        return true;
      });
      expect(armed, "one-shot overlap permit armed while the abandoned picker is still pending").toBe(true);
    };

    const readConfirmation = async () =>
      native.app.evaluate(() => {
        const state = (globalThis as unknown as {
          __sqwidixPresetConfirm?: { calls: number; pending: Map<number, unknown> };
        }).__sqwidixPresetConfirm;
        return {
          calls: state?.calls ?? -1,
          pending: state ? state.pending.size : -1,
        };
      });

    const waitForPendingConfirmation = async (expectedCalls: number) => {
      await expect.poll(
        async () => (await readConfirmation()).pending > 0,
        { message: "native preset import confirmation entered a real pending promise" },
      ).toBe(true);
      expect(await readConfirmation(), "stable pending checkpoint: exactly one unresolved native confirmation").toEqual({
        calls: expectedCalls,
        pending: 1,
      });
    };

    const releaseConfirmation = async (accepted: boolean, call: number) => {
      const released = await native.app.evaluate(async (_electron, input) => {
        const state = (globalThis as unknown as {
          __sqwidixPresetConfirm?: { pending: Map<number, { resolve: (accepted: boolean) => void }> };
        }).__sqwidixPresetConfirm;
        const pending = state?.pending.get(input.call);
        if (!pending) return false;
        pending.resolve(input.accepted);
        // Let the main-process continuation and IPC reply run before returning to the test.
        await new Promise<void>((resolve) => setImmediate(resolve));
        return true;
      }, { accepted, call });
      expect(released, `native confirmation #${call} was still pending when released`).toBe(true);
    };

    // Browser and React suppress real clicks on disabled controls, so a plain DOM click does not enter
    // pick(). Resolve the mounted React onClick handler through the React props key and invoke it directly
    // (outside disabled DOM suppression) to exercise the real pick() reentrancy guard.
    const startPickWithFastReentry = async (message: string) => {
      const result = await chooseButton.evaluate((button) => {
        // First mounted-handler entry starts pick() synchronously before React commits disabled state;
        // an actual DOM click then targets the still-enabled React control, and a second direct handler
        // entry deterministically re-enters pick() with the same pre-disable state.
        const element = button as HTMLButtonElement;
        const key = Object.getOwnPropertyNames(element).find((name) => name.startsWith("__reactProps$"));
        const props = key ? (element as unknown as Record<string, { onClick?: (event?: unknown) => void }>)[key] : undefined;
        const handler = props?.onClick;
        if (typeof handler !== "function") return { handlerFound: false, invocations: 0, clickAccepted: false };
        const event = new MouseEvent("click", { bubbles: true, cancelable: true });
        handler(event);
        const clickAccepted = element.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
        handler(event);
        return { handlerFound: true, invocations: 2, clickAccepted };
      });
      expect(result, message).toEqual({ handlerFound: true, invocations: 2, clickAccepted: true });
    };
    const invokeMountedPickHandler = async (times: number, message: string) => {
      const result = await chooseButton.evaluate((button, count) => {
        const element = button as HTMLButtonElement;
        const key = Object.getOwnPropertyNames(element).find((name) => name.startsWith("__reactProps$"));
        const props = key ? (element as unknown as Record<string, { onClick?: (event?: unknown) => void }>)[key] : undefined;
        const handler = props?.onClick;
        if (typeof handler !== "function") return { handlerFound: false, invocations: 0 };
        const event = new MouseEvent("click", { bubbles: true, cancelable: true });
        let invocations = 0;
        for (let i = 0; i < count; i += 1) {
          handler(event);
          invocations += 1;
        }
        return { handlerFound: true, invocations };
      }, times);
      expect(result, message).toEqual({ handlerFound: true, invocations: times });
    };

    // Renderer -> main -> renderer checkpoint on the same IPC channel, run after the main-side release
    // barrier has already dispatched the stale reply. Its promise continuation (including the guarded
    // finally) has run before the unchanged pending UI is asserted, without setTimeout/sleep racing.
    const settleRendererIpc = async () => {
      const checkpoint = await page.evaluate(async () => {
        const api = (window as Window & { harnessDesktop?: { rpc?: (request: { type: string }) => Promise<{ ok: boolean }> } }).harnessDesktop;
        if (!api || typeof api.rpc !== "function") return { bridgeReady: false, ok: false };
        const response = await api.rpc({ type: "app.info" });
        return { bridgeReady: true, ok: response.ok === true };
      });
      expect(checkpoint.bridgeReady, "sandboxed bridge is available for the renderer settlement checkpoint").toBe(true);
      expect(checkpoint.ok, "renderer settlement checkpoint round-trip succeeded").toBe(true);
    };

    const pickerFocus = () =>
      importDialog.evaluate((element) => {
        const dialog = element as HTMLDialogElement;
        const active = document.activeElement;
        const settingsDialog = document.querySelector<HTMLDialogElement>("dialog[data-escape-owner='settings']");
        return {
          dialogOpen: dialog.open,
          settingsOpen: settingsDialog?.open ?? false,
          activeConnected: active instanceof HTMLElement && active.isConnected,
          activeInsideDialog: Boolean(active && dialog.contains(active)),
          activeIsDialog: active === dialog,
          activeIsBody: active === document.body,
          activeDisabled: active instanceof HTMLElement ? active.matches(":disabled") : true,
        };
      });

    const expectPendingContainedFocus = async (): Promise<Awaited<ReturnType<typeof pickerFocus>>> => {
      const state = await pickerFocus();
      expect(state.dialogOpen, "import modal stays open while native picker is pending").toBe(true);
      expect(state.settingsOpen, "Settings stays open beneath import modal while picker is pending").toBe(true);
      expect(state.activeConnected, "pending focus target is connected").toBe(true);
      expect(state.activeIsBody, "pending focus never drops to the document body").toBe(false);
      expect(state.activeInsideDialog, "pending focus remains contained inside the import modal").toBe(true);
      expect(state.activeDisabled, "pending focus is not on a disabled control").toBe(false);
      return state;
    };

    const expectPendingControlsDisabled = async () => {
      await expect(chooseButton).toBeDisabled();
      await expect(trustBox).toBeDisabled();
      await expect(importButton).toBeDisabled();
      return expectPendingContainedFocus();
    };

    await trigger.click();
    await expect(importDialog).toBeVisible();
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText("No archive selected", { exact: true })).toBeVisible();
    await expect(trustBox).not.toBeChecked();
    await expect(importButton).toBeDisabled();

    // First native selection: synthetic archive A is accepted by real main (extension, regular file, size).
    await chooseButton.click();
    await waitForPendingPicker(1);
    expect((await expectPendingControlsDisabled()).activeIsDialog, "busy pending pick parks focus on the modal dialog").toBe(true);
    await releasePicker({ kind: "file", path: archiveA });
    await expect(chooseButton).toBeEnabled();
    await expect(chooseButton).toBeFocused();
    await expect(importButton).toBeEnabled();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("1 KiB", { exact: true })).toBeVisible();
    await expect(trustBox).not.toBeChecked();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    expect(await readPicker(), "picker A completed without a duplicate native selection").toEqual({
      calls: 1, inFlight: 0, maxInFlight: 1, reentrant: 0, pending: false,
    });

    // Mark archive A as trusted; Import stays enabled, but this trust must not carry over to another archive.
    await trustBox.focus();
    await expect(trustBox).toBeFocused();
    await page.keyboard.press("Space");
    await expect(trustBox).toBeChecked();
    await expect(importButton).toBeEnabled();

    // Cancelled native pick: archive A and its trusted checkbox stay unchanged. While pending, Tab wrapping
    // stays contained in the modal and a deliberate focus move to Cancel is not stolen on completion.
    await chooseButton.click();
    await waitForPendingPicker(2);
    expect((await expectPendingControlsDisabled()).activeIsDialog, "busy pending cancel parks focus on the modal dialog").toBe(true);
    await page.keyboard.press("Shift+Tab");
    await expect(cancelButton).toBeFocused();
    await expectPendingContainedFocus();
    await page.keyboard.press("Tab");
    await expect(closeButton).toBeFocused();
    await expectPendingContainedFocus();
    await page.keyboard.press("Shift+Tab");
    await expect(cancelButton).toBeFocused();
    await expectPendingContainedFocus();
    await releasePicker({ kind: "cancel" });
    await expect(chooseButton).toBeEnabled();
    await expect(cancelButton).toBeFocused();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toBeVisible();
    await expect(trustBox).toBeChecked();
    await expect(importButton).toBeEnabled();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    expect(await readPicker(), "cancelled pick leaves the prior archive and trust without a duplicate call").toEqual({
      calls: 2, inFlight: 0, maxInFlight: 1, reentrant: 0, pending: false,
    });

    // Failed native pick: real main rejects the wrong extension, and archive A plus its trust state stay unchanged.
    await chooseButton.click();
    await waitForPendingPicker(3);
    await expectPendingControlsDisabled();
    await releasePicker({ kind: "file", path: invalidArchive });
    await expect(importDialog.getByRole("alert")).toContainText("Choose a .tar.gz, .tgz or .tar preset archive");
    await expect(chooseButton).toBeEnabled();
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toBeVisible();
    await expect(trustBox).toBeChecked();
    await expect(importButton).toBeEnabled();
    expect(await readPicker(), "failed pick restores focus without a duplicate native selection").toEqual({
      calls: 3, inFlight: 0, maxInFlight: 1, reentrant: 0, pending: false,
    });

    // Fresh successful re-pick of synthetic archive B: B replaces A, the old trust is cleared, Import stays enabled.
    // Fast synchronous reentry starts pick(), attempts an actual DOM click before React disables the control,
    // and invokes the mounted React onClick handler again; pick()'s synchronous inFlightRef guard must keep
    // this to one native picker call.
    await startPickWithFastReentry("fast pre-disable reentry enters the mounted React onClick handler twice with one native picker call");
    await waitForPendingPicker(4);
    expect((await expectPendingControlsDisabled()).activeIsDialog, "busy pending re-pick parks focus on the modal dialog").toBe(true);
    // Invoking the mounted React onClick handler twice while busy must hit the pick() guard, not main.
    await invokeMountedPickHandler(2, "while busy, direct React onClick reentry still enters the guarded pick() handler twice");
    expect(await readPicker(), "no reentrant or duplicate native picker call while pending").toEqual({
      calls: 4, inFlight: 1, maxInFlight: 1, reentrant: 0, pending: true,
    });
    await releasePicker({ kind: "file", path: archiveB });
    await expect(chooseButton).toBeEnabled();
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText("synthetic-b.tar.gz", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("3 KiB", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toHaveCount(0);
    await expect(trustBox).not.toBeChecked();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    await expect(importButton).toBeEnabled();
    expect(await readPicker(), "re-pick B completed with a single native selection").toEqual({
      calls: 4, inFlight: 0, maxInFlight: 1, reentrant: 0, pending: false,
    });

    // Close/reopen while an old native picker is still pending: the abandoned call stays unresolved in
    // main, but the reopened session must start fresh with enabled controls and initial focus on Choose.
    await chooseButton.click();
    await waitForPendingPicker(5);
    expect((await expectPendingControlsDisabled()).activeIsDialog, "busy pending pick before close parks focus on the modal dialog").toBe(true);
    await closeButton.click();
    await expect(importDialog).toHaveCount(0);
    await expect(settings).toBeVisible();
    await expect(trigger).toBeFocused();
    expect(await readPicker(), "closing while busy leaves the abandoned native picker pending once").toEqual({
      calls: 5, inFlight: 1, maxInFlight: 1, reentrant: 0, pending: true,
    });

    await trigger.click();
    await expect(importDialog).toBeVisible();
    await expect(chooseButton).toBeEnabled();
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText("No archive selected", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("synthetic-b.tar.gz", { exact: true })).toHaveCount(0);
    await expect(trustBox).not.toBeChecked();
    await expect(trustBox).toBeEnabled();
    await expect(importButton).toBeDisabled();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    const reopenedFocus = await pickerFocus();
    expect(reopenedFocus.activeConnected, "reopened dialog focus target is connected").toBe(true);
    expect(reopenedFocus.activeInsideDialog, "reopened dialog keeps focus contained").toBe(true);
    expect(reopenedFocus.activeIsBody, "reopened dialog focus never drops to document body").toBe(false);
    expect(await readPicker(), "reopening while the old picker is pending does not start another native picker").toEqual({
      calls: 5, inFlight: 1, maxInFlight: 1, reentrant: 0, pending: true,
    });

    // Start a new-session native picker while the abandoned one is still pending using a one-shot overlap
    // permit; the old double-call guard remains active after the permit is consumed.
    await allowOneOverlappingPicker();
    await chooseButton.click();
    await waitForPickerState(
      { calls: 6, inFlight: 2, maxInFlight: 2, reentrant: 0, pending: true },
      "new-session picker overlaps the abandoned pending picker exactly once",
    );
    expect((await expectPendingControlsDisabled()).activeIsDialog, "new-session pending picker parks focus on the modal dialog").toBe(true);
    await invokeMountedPickHandler(2, "after the one-shot overlap permit is consumed, direct React onClick reentry while busy cannot start a third native picker");
    expect(await readPicker(), "no reentrant native picker call after the one-shot overlap permit is consumed").toEqual({
      calls: 6, inFlight: 2, maxInFlight: 2, reentrant: 0, pending: true,
    });

    // Settling the abandoned old-session picker (#5) with archive A must not alter the new session: no archive
    // is populated, no error appears, and the new pending busy state and parked modal focus remain intact.
    await releasePicker({ kind: "file", path: archiveA }, 5);
    await settleRendererIpc();
    await expect(importDialog).toBeVisible();
    await expect(importDialog.getByText("No archive selected", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toHaveCount(0);
    await expect(importDialog.getByText("synthetic-b.tar.gz", { exact: true })).toHaveCount(0);
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    expect((await expectPendingControlsDisabled()).activeIsDialog, "stale settlement keeps new busy state disabled and parked focus intact").toBe(true);
    expect(await readPicker(), "stale settlement leaves only the new native picker pending").toEqual({
      calls: 6, inFlight: 1, maxInFlight: 2, reentrant: 0, pending: true,
    });

    // Settling the new-session picker (#6) with archive B populates the fresh session and restores controls.
    await releasePicker({ kind: "file", path: archiveB }, 6);
    await expect(chooseButton).toBeEnabled();
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText("synthetic-b.tar.gz", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("3 KiB", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toHaveCount(0);
    await expect(trustBox).not.toBeChecked();
    await expect(trustBox).toBeEnabled();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    await expect(importButton).toBeEnabled();
    expect(await readPicker(), "new-session picker completes after stale settlement with no duplicate native call").toEqual({
      calls: 6, inFlight: 0, maxInFlight: 2, reentrant: 0, pending: false,
    });

    // Stale import settlement: with archive B selected, Import starts the real native owner confirmation.
    // Hold that confirmation pending, close/reopen, start a new-session picker, then decline the abandoned
    // confirmation; stale confirmImport() settlement must neither clear the new busy state nor alter the session.
    await importButton.click();
    await waitForPendingConfirmation(1);
    expect((await expectPendingControlsDisabled()).activeIsDialog, "pending import confirmation disables controls and parks focus on the modal dialog").toBe(true);
    await closeButton.click();
    await expect(importDialog).toHaveCount(0);
    await expect(settings).toBeVisible();
    await expect(trigger).toBeFocused();
    expect(await readConfirmation(), "closing while import confirmation is pending keeps the abandoned confirmation pending").toEqual({
      calls: 1, pending: 1,
    });

    await trigger.click();
    await expect(importDialog).toBeVisible();
    await expect(chooseButton).toBeEnabled();
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText("No archive selected", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("synthetic-b.tar.gz", { exact: true })).toHaveCount(0);
    await expect(trustBox).not.toBeChecked();
    await expect(trustBox).toBeEnabled();
    await expect(importButton).toBeDisabled();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);

    await chooseButton.click();
    await waitForPickerState(
      { calls: 7, inFlight: 1, maxInFlight: 2, reentrant: 0, pending: true },
      "new-session picker #7 enters a pending promise while the stale import confirmation remains pending",
    );
    expect((await expectPendingControlsDisabled()).activeIsDialog, "new-session picker #7 parks focus on the modal dialog").toBe(true);
    await releaseConfirmation(false, 1);
    await settleRendererIpc();
    await expect(importDialog).toBeVisible();
    await expect(importDialog.getByText("No archive selected", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toHaveCount(0);
    await expect(importDialog.getByText("synthetic-b.tar.gz", { exact: true })).toHaveCount(0);
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    expect(await readConfirmation(), "stale declined confirmation settled cleanly").toEqual({ calls: 1, pending: 0 });
    expect((await expectPendingControlsDisabled()).activeIsDialog, "stale import settlement leaves the new session busy state disabled and parked focus intact").toBe(true);
    expect(await readPicker(), "stale import settlement leaves the new native picker pending once").toEqual({
      calls: 7, inFlight: 1, maxInFlight: 2, reentrant: 0, pending: true,
    });

    await releasePicker({ kind: "file", path: archiveA }, 7);
    await expect(chooseButton).toBeEnabled();
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("1 KiB", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("synthetic-b.tar.gz", { exact: true })).toHaveCount(0);
    await expect(trustBox).not.toBeChecked();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    await expect(importButton).toBeEnabled();
    expect(await readPicker(), "new-session picker #7 completes after stale import settlement with no duplicate native call").toEqual({
      calls: 7, inFlight: 0, maxInFlight: 2, reentrant: 0, pending: false,
    });

    await cancelButton.click();
    await expect(importDialog).toHaveCount(0);
    await expect(settings).toBeVisible();
    await expect(trigger).toBeFocused();
  } catch (error) {
    primaryFailure = error;
  }
  try {
    cleanupReport = await native.cleanup();
  } catch (cleanupError) {
    if (primaryFailure) throw primaryFailure;
    throw cleanupError;
  }
  if (primaryFailure) throw primaryFailure;
  expect(cleanupReport, "bounded native cleanup report").toBeDefined();
  expect(cleanupReport!.schema, "cleanup report schema").toBe(FIRST_FIVE_CLEANUP_SCHEMA);
  expect(cleanupReport!.started, "bounded cleanup started").toBe(true);
  expect(cleanupReport!.profileRemoved, "temporary private profile removed after Electron exit").toBe(true);
  expect(cleanupReport!.exitConfirmed, "Electron process exit confirmed after bounded cleanup").toBe(true);
  expect(cleanupReport!.issues, "bounded native cleanup recorded no issues").toEqual([]);
});
