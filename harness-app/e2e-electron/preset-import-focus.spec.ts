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

    const setArchivePicker = async (response: { kind: "file"; path: string } | { kind: "cancel" }) => {
      await native.app.evaluate(
        ({ dialog }, input) => {
          const target = dialog as unknown as Record<string, unknown>;
          target.showOpenDialog = async (...args: unknown[]) => {
            // Keep the native picker pending briefly so busy/disabled behavior is observable.
            await new Promise((resolve) => setTimeout(resolve, 300));
            const options = args.at(-1) as { properties?: string[] } | undefined;
            if (options?.properties?.includes("openDirectory")) {
              return { canceled: false, filePaths: [input.workspace] };
            }
            if (input.canceled || !input.filePath) return { canceled: true, filePaths: [] };
            return { canceled: false, filePaths: [input.filePath] };
          };
        },
        {
          workspace: native.workspace,
          canceled: response.kind === "cancel",
          filePath: response.kind === "file" ? response.path : null,
        },
      );
    };

    await trigger.click();
    await expect(importDialog).toBeVisible();
    await expect(chooseButton).toBeFocused();
    await expect(importDialog.getByText("No archive selected", { exact: true })).toBeVisible();
    await expect(trustBox).not.toBeChecked();
    await expect(importButton).toBeDisabled();

    // First native selection: synthetic archive A is accepted by real main (extension, regular file, size).
    await setArchivePicker({ kind: "file", path: archiveA });
    await chooseButton.click();
    await expect(chooseButton).toBeDisabled();
    await expect(importButton).toBeDisabled();
    await expect(chooseButton).toBeEnabled();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("1 KiB", { exact: true })).toBeVisible();
    await expect(importButton).toBeEnabled();
    await expect(trustBox).not.toBeChecked();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);

    // Mark archive A as trusted; Import stays enabled, but this trust must not carry over to another archive.
    await trustBox.focus();
    await expect(trustBox).toBeFocused();
    await page.keyboard.press("Space");
    await expect(trustBox).toBeChecked();
    await expect(importButton).toBeEnabled();

    // Cancelled native pick: archive A and its trusted checkbox stay unchanged.
    await setArchivePicker({ kind: "cancel" });
    await chooseButton.click();
    await expect(chooseButton).toBeDisabled();
    await expect(importButton).toBeDisabled();
    await expect(chooseButton).toBeEnabled();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toBeVisible();
    await expect(trustBox).toBeChecked();
    await expect(importButton).toBeEnabled();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);

    // Failed native pick: real main rejects the wrong extension, and archive A plus its trust state stay unchanged.
    await setArchivePicker({ kind: "file", path: invalidArchive });
    await chooseButton.click();
    await expect(chooseButton).toBeDisabled();
    await expect(importButton).toBeDisabled();
    await expect(importDialog.getByRole("alert")).toContainText("Choose a .tar.gz, .tgz or .tar preset archive");
    await expect(chooseButton).toBeEnabled();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toBeVisible();
    await expect(trustBox).toBeChecked();
    await expect(importButton).toBeEnabled();

    // Fresh successful re-pick of synthetic archive B: B replaces A, the old trust is cleared, Import stays enabled.
    await setArchivePicker({ kind: "file", path: archiveB });
    await chooseButton.click();
    await expect(chooseButton).toBeDisabled();
    await expect(importButton).toBeDisabled();
    await expect(chooseButton).toBeEnabled();
    await expect(importDialog.getByText("synthetic-b.tar.gz", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("3 KiB", { exact: true })).toBeVisible();
    await expect(importDialog.getByText("synthetic-a.tar.gz", { exact: true })).toHaveCount(0);
    await expect(trustBox).not.toBeChecked();
    await expect(importDialog.getByRole("alert")).toHaveCount(0);
    await expect(importButton).toBeEnabled();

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
