import { expect, test, type Page } from "@playwright/test";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { openCycleDetails } from "../e2e/composer-launch";
import { expectVisibleKeyboardFocusRing } from "../e2e/focus-ring";
import { launchIsolatedElectron, SQWIDIX_NATIVE_ENGINE } from "./support/native-lifecycle";

/*
 * Canonical native Electron regression, discovered by `playwright.electron.config.ts` (testDir `./e2e-electron`).
 * Runs against the real Sqwidix Electron main process, sandboxed preload bridge and production renderer from a
 * temporary isolated profile. The ordinary composer suite stays in `e2e/shell-composer.spec.ts` (Chromium).
 */

// `e2e-electron/..` is the harness-app directory that contains `dist/main` and `dist/renderer`.
const appDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");

const editor = (page: Page) => page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
const feed = (page: Page) => page.locator(".hc-feed");
const status = (page: Page) => page.getByRole("region", { name: /^(Cycle status|Статус цикла)$/ });
const modeChip = (page: Page) => page.getByRole("button", { name: /^(Access mode|Режим доступа):/ });
const menu = (page: Page) => page.getByRole("menu");
const pickMode = async (page: Page, label: string | RegExp) => {
  await modeChip(page).click();
  await menu(page).getByRole("menuitemradio").filter({ hasText: label }).click();
};

const queuedButton = (page: Page, count = 1) => page.getByRole("button", { name: `Queued follow-ups (${count})`, exact: true });
const nextInComposer = (page: Page) => page.getByRole("button", { name: "Next in composer", exact: true });
const resumeQueueButton = (page: Page) => page.getByRole("button", { name: "Resume queue", exact: true });
const frozenBadge = (page: Page) => page.getByTestId("followup-frozen-badge");
const claimRefused = (page: Page) => page.locator('[data-error-code="followup_claim_refused"]');
const decisionStop = (page: Page) => page.locator(".hc-decide-tools").getByRole("button", { name: "Stop", exact: true });
const PREVIEW_QUEUE_KEY = "sha256:localpreview0000:default";

async function queueEntryCount(page: Page, queueKey = PREVIEW_QUEUE_KEY) {
  return page.evaluate((key) => {
    const raw = localStorage.getItem("sqwidix:followup_queue_v1");
    if (!raw) return 0;
    const parsed = JSON.parse(raw) as { items?: Record<string, unknown[] | undefined> };
    return parsed.items?.[key]?.length ?? 0;
  }, queueKey);
}

/** Fake-engine UI path in the native renderer: real queue and decision controls, no provider or engine call. */
async function terminalControlsFlow(page: Page) {
  const queued = "Queued next action";

  // A running cycle queues from the real composer instead of starting a second cycle.
  await editor(page).fill("Running before plan");
  await editor(page).press("Enter");
  await expect(editor(page)).toHaveValue("");
  await expect(feed(page).locator(".hc-user")).toContainText("Running before plan");
  await expect(page.locator(".hc-send.hc-send-stop")).toBeVisible();
  await editor(page).fill(queued);
  await editor(page).press("Enter");
  await expect(editor(page)).toHaveValue("");
  await expect(queuedButton(page, 1)).toBeVisible();

  await openCycleDetails(page);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "running");
  await page.locator(".hc-send.hc-send-stop").click();
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "stopped");
  await expect(page.locator(".hc-send")).toHaveAttribute("aria-label", "Send");
  await expect(editor(page)).toBeVisible();
  await expect(frozenBadge(page)).toBeVisible();
  await resumeQueueButton(page).click();
  await expect(frozenBadge(page)).toHaveCount(0);
  await expect(nextInComposer(page)).toBeVisible();
  const close = page.getByRole("button", { name: "Close right pane", exact: true });
  if (await close.isVisible().catch(() => false)) await close.click();
  await expect(status(page)).toHaveCount(0);

  // waiting_plan genuinely blocks the composer and queue handoff.
  await pickMode(page, "Plan only");
  await expect(modeChip(page)).toHaveAttribute("data-mode", "plan");
  await editor(page).fill("Plan waiting run");
  await editor(page).press("Enter");
  const review = page.getByRole("region", { name: "Pre-edit plan review" });
  await expect(review).toBeVisible();
  await openCycleDetails(page);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "waiting_plan");
  await expect(editor(page)).toHaveCount(0);
  await expect(queuedButton(page, 1)).toBeVisible();
  await expect(frozenBadge(page)).toHaveCount(0);
  await expect(nextInComposer(page)).toHaveCount(0);
  await expect(claimRefused(page)).toHaveCount(0);

  // Terminal stop clears the plan gate, reopens the composer, and lets the queued item hand off.
  await decisionStop(page).click();
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "stopped");
  await expect(review).toHaveCount(0);
  await expect(editor(page)).toBeVisible();
  await expect(frozenBadge(page)).toBeVisible();
  await resumeQueueButton(page).click();
  await expect(frozenBadge(page)).toHaveCount(0);
  await expect(nextInComposer(page)).toBeVisible();
  await nextInComposer(page).click();
  await expect(editor(page)).toHaveValue(queued);
  await expect(editor(page)).toBeFocused();
  await expect(claimRefused(page)).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Follow-up queue" })).toHaveCount(0);
  await expect.poll(() => queueEntryCount(page)).toBe(0);

  // The handed-off draft is a real composer draft and starts the next cycle on Enter.
  await editor(page).press("Enter");
  await expect(feed(page).locator(".hc-user")).toContainText(queued);
}

test("Electron terminal controls: keyboard focus ring, waiting_plan block and stop handoff", async () => {
  test.setTimeout(120_000);
  test.info().annotations.push({
    type: "runtime-target",
    description: "Native Electron BrowserWindow (playwright.electron.config.ts): real main, sandboxed preload and production renderer with a temporary profile",
  });
  const native = await launchIsolatedElectron(appDir);
  try {
    const { page, engine, receipt } = native;
    const message = editor(page);
    await expect(message).toBeVisible({ timeout: 15_000 });
    expect(receipt.schema, "authentic runtime receipt schema").toBe(SQWIDIX_NATIVE_ENGINE);
    expect(receipt.engine, "launch receipt engine identity").toEqual(engine);
    expect(engine.type, "real Electron engine type").toBe("electron");
    expect(engine.version, "Electron runtime version from the launched app").toMatch(/^\d+\./);
    expect(receipt.main.name, "real first-party Electron app name").toBe("Sqwidix");
    expect(receipt.renderer.protocol, "real Electron renderer is loaded through file://").toBe("file:");
    expect(receipt.renderer.bridgeReady, "sandboxed preload bridge is available").toBe(true);
    expect(receipt.renderer.nodeGlobalsHidden, "renderer has no Node globals").toBe(true);
    expect(receipt.renderer.userAgent, "renderer reports the actual Electron runtime").toContain(`Electron/${engine.version}`);
    expect(receipt.health, "real preload bridge app.info mock health").toMatchObject({ kind: "mock", rpc: "app.info", ok: true, profile: "missing" });
    expect(receipt.isolation.cli, "isolated pinned CLI").toBe("/bin/false");
    expect(receipt.isolation.ownerApiBase, "unreachable owner API").toBe("https://127.0.0.1:1");
    const look = await expectVisibleKeyboardFocusRing(page, message);
    await test.info().attach("electron-message-focus-ring.json", {
      body: JSON.stringify({ ...look, engine, receipt }, null, 2),
      contentType: "application/json",
    });
    await terminalControlsFlow(page);
  } finally {
    await native.cleanup();
  }
});
