import { expect, test, type Page } from "@playwright/test";
import { readFile, writeFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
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
 * Native Electron regression for the full-access confirmation modal (W046-07, v0.1.5.0 W4).
 * Uses the real Sqwidix Electron main process, sandboxed preload bridge and production renderer
 * from a temporary isolated profile via the shared trusted first-five launcher.
 */

const appDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const modeChip = (page: Page) => page.getByRole("button", { name: /^(Access mode|Режим доступа):/ });
const menu = (page: Page) => page.getByRole("menu");
const modalTitle = /^(Enable full access\?|Включить полный доступ\?)$/;
const fullAccessEntry = /^(Full access|Полный доступ)/;
const cancelLabel = /^(Cancel|Отмена)$/;
const enableLabel = /^(Enable|Включить)$/;

test("Electron full-access modal is a window-level modal with viewport scrim, focus trap, focus restore and risk gating", async () => {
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

    // Synthetic fixture writes in the private temporary root stay permitted (native automation/bridge intact).
    const synthetic = join(native.root, "full-access-modal-synthetic.txt");
    await writeFile(synthetic, "synthetic full-access fixture\n", { mode: 0o600 });
    expect(await readFile(synthetic, "utf8")).toContain("synthetic full-access fixture");

    const chip = modeChip(page);
    await expect(chip).toBeVisible({ timeout: 15_000 });
    const initialMode = await chip.getAttribute("data-mode");
    expect(initialMode, "initial access mode recorded for no-bypass checks").not.toBe("ultra");

    const openModal = async () => {
      await chip.click();
      // Match by computed menuitemradio accessible name (label prefix), not arbitrary description content.
      const entry = menu(page).getByRole("menuitemradio", { name: fullAccessEntry });
      await expect(entry).toHaveAttribute("aria-checked", "false");
      await entry.click();
      const dialog = page.getByRole("dialog", { name: modalTitle });
      await expect(dialog).toBeVisible();
      return dialog;
    };

    const dialog = await openModal();

    // Real window modal: native top-layer dialog portaled to body; scrim covers the whole viewport.
    const modalState = await dialog.evaluate((element) => {
      const dialogElement = element as HTMLDialogElement;
      const scrim = dialogElement.querySelector<HTMLElement>('[data-testid="full-access-scrim"]');
      const rect = scrim?.getBoundingClientRect();
      const style = scrim ? window.getComputedStyle(scrim) : null;
      return {
        isDialog: dialogElement instanceof HTMLDialogElement,
        open: dialogElement.open,
        modal: dialogElement.matches(":modal"),
        portaledToBody: dialogElement.parentElement === document.body,
        outsideComposer: !dialogElement.closest(".hc-composer-wrap"),
        scrimRect: rect ? { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom, width: rect.width, height: rect.height } : null,
        viewport: { width: window.innerWidth, height: window.innerHeight },
        scrimBackground: style?.backgroundColor ?? null,
        focusInside: Boolean(document.activeElement instanceof HTMLElement && dialogElement.contains(document.activeElement)),
      };
    });
    expect(modalState.isDialog, "native HTMLDialogElement").toBe(true);
    expect(modalState.open, "dialog is open").toBe(true);
    expect(modalState.modal, "dialog was opened with showModal() in the top layer").toBe(true);
    expect(modalState.portaledToBody, "dialog is portaled to document.body").toBe(true);
    expect(modalState.outsideComposer, "dialog is not nested in the composer wrap").toBe(true);
    expect(modalState.scrimRect, "full-access scrim exists").not.toBeNull();
    expect(modalState.scrimRect!.left).toBeLessThanOrEqual(0.5);
    expect(modalState.scrimRect!.top).toBeLessThanOrEqual(0.5);
    expect(modalState.scrimRect!.right).toBeGreaterThanOrEqual(modalState.viewport.width - 0.5);
    expect(modalState.scrimRect!.bottom).toBeGreaterThanOrEqual(modalState.viewport.height - 0.5);
    expect(modalState.scrimRect!.width).toBeGreaterThanOrEqual(modalState.viewport.width - 1);
    expect(modalState.scrimRect!.height).toBeGreaterThanOrEqual(modalState.viewport.height - 1);
    expect(modalState.scrimBackground, "scrim paints a dimming background").not.toBe("rgba(0, 0, 0, 0)");
    expect(modalState.focusInside, "initial focus starts inside the dialog").toBe(true);

    // Background stays covered and non-interactive: no pointer hit or programmatic focus can escape.
    const background = await page.evaluate(() => {
      const chipElement = document.querySelector<HTMLElement>(".hc-chip-mode");
      const scrim = document.querySelector<HTMLElement>('[data-testid="full-access-scrim"]');
      const dialogElement = scrim?.closest<HTMLDialogElement>("dialog") ?? null;
      if (!chipElement || !scrim || !dialogElement) return { found: false };
      const rect = chipElement.getBoundingClientRect();
      const topAtChip = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
      const before = document.activeElement;
      chipElement.focus();
      return {
        found: true,
        beforeInside: Boolean(before && dialogElement.contains(before)),
        chipCoveredByModal: Boolean(topAtChip && (topAtChip === dialogElement || dialogElement.contains(topAtChip))),
        focusStayedInside: Boolean(document.activeElement && dialogElement.contains(document.activeElement)),
        focusMovedToBackground: document.activeElement === chipElement,
      };
    });
    expect(background.found, "background chip and modal scrim exist").toBe(true);
    expect(background.beforeInside, "focus was inside modal before background focus attempt").toBe(true);
    expect(background.chipCoveredByModal, "background chip is covered by the window-covering scrim/dialog").toBe(true);
    expect(background.focusStayedInside, "focus remains inside the modal after background focus attempt").toBe(true);
    expect(background.focusMovedToBackground, "background element cannot receive focus through the modal").toBe(false);

    const checkbox = dialog.getByRole("checkbox");
    const cancel = dialog.getByRole("button", { name: cancelLabel });
    const enable = dialog.getByRole("button", { name: enableLabel });
    await expect(checkbox).not.toBeChecked();
    await expect(enable).toBeDisabled();
    await expect(cancel).toBeEnabled();

    // Full Tab/Shift+Tab cycle inside the dialog; Enable joins only after the risk checkbox checks.
    await page.keyboard.press("Tab");
    await expect(checkbox).toBeFocused();
    await page.keyboard.press("Space");
    await expect(checkbox).toBeChecked();
    await expect(enable).toBeEnabled();
    await page.keyboard.press("Tab");
    await expect(cancel).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(enable).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(checkbox).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(enable).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(cancel).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(checkbox).toBeFocused();

    // Unchecking disables Enable again and removes it from the focus cycle.
    await page.keyboard.press("Space");
    await expect(checkbox).not.toBeChecked();
    await expect(enable).toBeDisabled();
    await page.keyboard.press("Tab");
    await expect(cancel).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(checkbox).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(cancel).toBeFocused();
    const contained = await page.evaluate(() => Boolean(document.activeElement?.closest("dialog.sq-fullaccess-dialog")));
    expect(contained, "focus remains inside the dialog after forward and reverse wrapping").toBe(true);

    // Cancel closes, restores focus to the invoking mode chip and never bypasses confirmation.
    await cancel.click();
    await expect(dialog).toHaveCount(0);
    await expect(chip).toBeFocused();
    await expect(chip).toHaveAttribute("data-mode", initialMode!);

    // Escape closes through the shared escape layer, restores the chip and resets the checkbox.
    const escaped = await openModal();
    await expect(escaped.getByRole("checkbox")).not.toBeChecked();
    await expect(escaped.getByRole("button", { name: enableLabel })).toBeDisabled();
    await page.keyboard.press("Escape");
    await expect(escaped).toHaveCount(0);
    await expect(chip).toBeFocused();
    await expect(chip).toHaveAttribute("data-mode", initialMode!);

    // Confirming only after acknowledgement enables full access and restores focus to the chip.
    const confirmed = await openModal();
    const confirmCheckbox = confirmed.getByRole("checkbox");
    const confirmEnable = confirmed.getByRole("button", { name: enableLabel });
    await expect(confirmEnable).toBeDisabled();
    await confirmCheckbox.check();
    await expect(confirmEnable).toBeEnabled();
    await confirmEnable.click();
    await expect(confirmed).toHaveCount(0);
    await expect(chip).toHaveAttribute("data-mode", "ultra");
    await expect(chip).toBeFocused();
    expect(await page.evaluate(() => Boolean(document.activeElement instanceof HTMLElement && document.activeElement.isConnected))).toBe(true);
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
