import { expect, test, type Page } from "@playwright/test";
import { existsSync, realpathSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { openCycleDetails } from "../e2e/composer-launch";
import { expectVisibleKeyboardFocusRing } from "../e2e/focus-ring";
import { launchIsolatedElectron, SQWIDIX_NATIVE_ENGINE } from "./support/native-lifecycle";
import * as nativeProject from "./support/native-project";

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

/** Same preview folder token as renderer/cycle/store.tsx for the fake engine's per-folder scope. */
function previewFolderToken(folderId: string) {
  return `sha256:${folderId.replace(/-/g, "").slice(0, 16).padEnd(16, "0")}`;
}

async function queueEntryCount(page: Page, queueKey: string) {
  return page.evaluate((key) => {
    const raw = localStorage.getItem("sqwidix:followup_queue_v1");
    if (!raw) return 0;
    const parsed = JSON.parse(raw) as { items?: Record<string, unknown[] | undefined> };
    return parsed.items?.[key]?.length ?? 0;
  }, queueKey);
}

/** Fake-engine UI path in the native renderer: real bound project, queue and decision controls, no provider call. */
async function terminalControlsFlow(page: Page, folderId: string, folderName: string) {
  const queued = "Queued next action";
  const queueKey = `${previewFolderToken(folderId)}:default`;
  await expect(page.locator(".hc-composer-proj .hc-folder")).toHaveText(folderName);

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
  // The queued row belongs to the bound project's real per-folder fake-engine scope.
  await expect.poll(() => queueEntryCount(page, queueKey)).toBe(1);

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
  await expect.poll(() => queueEntryCount(page, queueKey)).toBe(0);

  // Close the pane focused on the previous cycle so the next status read targets the newly launched one.
  const closeAfterStop = page.getByRole("button", { name: "Close right pane", exact: true });
  if (await closeAfterStop.isVisible().catch(() => false)) await closeAfterStop.click();
  await expect(status(page)).toHaveCount(0);

  // The handed-off draft is a real composer draft and starts the next cycle on Enter (plan mode).
  await editor(page).press("Enter");
  await expect(feed(page).locator(".hc-user")).toContainText(queued);
  const nextPlan = page.getByRole("region", { name: "Pre-edit plan review" });
  await expect(nextPlan).toBeVisible();
  await expect(editor(page)).toHaveCount(0);
  await openCycleDetails(page);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "waiting_plan");
  // Stopping the newly launched plan proves the accepted Enter cleared the draft.
  await decisionStop(page).click();
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "stopped");
  await expect(editor(page)).toBeVisible();
  await expect(editor(page)).toHaveValue("");
}

test("Electron terminal controls: keyboard focus ring, waiting_plan block and stop handoff", async () => {
  test.setTimeout(120_000);
  test.info().annotations.push({
    type: "runtime-target",
    description: "Native Electron BrowserWindow (playwright.electron.config.ts): real main, sandboxed preload and production renderer with a temporary profile",
  });
  const native = await launchIsolatedElectron(appDir, { bootstrap: nativeProject });
  try {
    const { page, engine, receipt } = native;
    const message = editor(page);
    await expect(message).toBeVisible({ timeout: 15_000 });
    expect(receipt.schema, "authentic runtime receipt schema").toBe(SQWIDIX_NATIVE_ENGINE);
    expect(receipt.engine, "launch receipt engine identity").toEqual(engine);
    expect(engine.type, "real Electron engine type").toBe("electron");
    expect(engine.version, "Electron runtime version from the launched app").toMatch(/^\d+\./);
    // Launch went through @playwright/test's pinned Electron preload loader, not a duplicated custom loader.
    expect(receipt.loader.preloadFlag, "loader passed to Electron through the -r preload flag").toBe("-r");
    expect(receipt.loader.path, "resolved Playwright Electron loader path").toMatch(/^\/.*playwright-core\/lib\/server\/electron\/loader\.js$/);
    expect(existsSync(receipt.loader.path), "pinned Playwright loader file exists on disk").toBe(true);
    expect(receipt.loader.version, "installed Playwright core version for the loader").toMatch(/^\d+\.\d+\.\d+/);
    expect(receipt.main.executable, "real Electron executable from main process.execPath").toMatch(/^\//);
    expect(existsSync(receipt.main.executable), "real Electron executable exists on disk").toBe(true);
    expect(receipt.main.name, "real first-party Electron app name").toBe("Sqwidix");
    expect(receipt.renderer.protocol, "real Electron renderer is loaded through file://").toBe("file:");
    expect(receipt.renderer.bridgeReady, "sandboxed preload bridge is available").toBe(true);
    expect(receipt.renderer.nodeGlobalsHidden, "renderer has no Node globals").toBe(true);
    expect(receipt.renderer.userAgent, "renderer reports the actual Electron runtime").toContain(`Electron/${engine.version}`);
    expect(receipt.health, "real preload bridge app.info mock health").toMatchObject({ kind: "mock", rpc: "app.info", ok: true, profile: "missing" });
    expect(receipt.isolation.cli, "isolated pinned CLI").toBe("/bin/false");
    expect(receipt.isolation.ownerApiBase, "unreachable owner API").toBe("https://127.0.0.1:1");

    // Real trusted private project bound through the native picker and preload bridge.
    const diagnostics = native.diagnostics();
    const launch = diagnostics.launch;
    expect(launch, "bounded lifecycle recorded the resolved launch").toBeDefined();
    if (!launch) throw new Error("bounded lifecycle launch diagnostics missing after Electron readiness");
    expect(launch.loader, "launch loader matches the runtime receipt").toEqual(receipt.loader);
    expect(realpathSync(launch.executable), "launch executable resolves to the real Electron binary").toBe(receipt.main.executable);
    expect(diagnostics.setup.stage, "native project setup completed").toBe("done");
    expect(diagnostics.setup.prepare, "private project preparation succeeded").toBe("ok");
    expect(diagnostics.setup.pickerInstall, "constrained picker installed before the window").toBe("ok");
    expect(diagnostics.setup.folderBind, "folder binding through the real preload bridge succeeded").toBe("ok");
    expect(diagnostics.setup.bindingReloaded, "renderer reloaded once after binding").toBe(true);
    expect(diagnostics.setup.pickerReceipt, "native picker receipt summary").toMatchObject({
      schema: "SQWIDIX_NATIVE_PICKER_RECEIPT", parentVerified: true, selectedTargetVerified: true,
    });
    expect(diagnostics.setup.pickerReceipt?.calls, "picker dialog invocations recorded").toBeGreaterThanOrEqual(1);
    expect(diagnostics.setup.pickerReceipt?.openDirectoryCalls, "constrained openDirectory selections recorded").toBeGreaterThanOrEqual(1);
    expect(diagnostics.setup.ipc, "bridge app.info and folder.list succeeded").toEqual({ appInfo: "ok", folderList: "ok" });
    expect(diagnostics.stages.length, "lifecycle recorded stages").toBeGreaterThan(0);
    expect(diagnostics.stages.every((stage) => stage.outcome === "ok"), "all recorded lifecycle stages succeeded").toBe(true);
    const stageNames = diagnostics.stages.map((stage) => stage.name);
    expect(stageNames, "main, window, renderer, project binding and composer stages ran").toEqual(
      expect.arrayContaining(["Electron main inspection", "First Electron window", "Renderer domcontentloaded", "Project folder binding", "Project folder bound check", "Rendered composer", "Renderer bridge probe"]),
    );
    const startup = diagnostics.startup;
    expect(startup, "bounded startup snapshot after bound project is ready").toBeDefined();
    if (!startup) throw new Error("bounded startup snapshot missing after launch");
    expect(startup.phase, "startup snapshot was captured in the composer phase").toBe("composer");
    expect(startup.project.configured, "private project bootstrap configured").toBe(true);
    expect(startup.project.cli, "app keeps pinned isolated CLI").toBe("/bin/false");
    expect(startup.project.preparedCli, "real private CLI prepared project trust").toEqual(expect.stringMatching(/^\//));
    expect(startup.project.grantOperation, "bridge exposes cycle.grant").toBe(true);
    expect(startup.project.boundFolderCount, "bridge folder.list has the bound project").toBe(1);
    const boundFolderId = startup.project.boundFolderId;
    const boundFolderName = startup.project.boundFolderName;
    expect(boundFolderId, "bound private project folder id").toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
    expect(boundFolderName, "bound private project folder name").toBe("project");
    expect(startup.bridge.folderList.ok, "real preload folder.list succeeds").toBe(true);
    expect(startup.bridge.folderList.ids, "folder.list carries the bound folder").toEqual([boundFolderId]);
    expect(startup.bridge.folderList.names, "folder.list carries the private project name").toEqual([boundFolderName]);
    // The renderer resolves its bound folder through the async folder.list effect after reload; wait on the
    // live DOM rather than requiring the earlier snapshot to have caught the already-updated label.
    await expect(page.locator(".hc-composer-proj .hc-folder"), "composer project picker shows the bound project").toHaveText(boundFolderName);
    expect(startup.selectors.composer, "composer rendered for the bound project").toBeGreaterThan(0);
    expect(startup.selectors.visibleMessageTextboxes, "visible Message textbox rendered").toBeGreaterThan(0);
    expect(startup.errors.pageErrorCount, "no renderer page errors during startup").toBe(0);
    if (!boundFolderId || !boundFolderName) throw new Error("bound private project identity missing from startup snapshot");

    const look = await expectVisibleKeyboardFocusRing(page, message);
    await test.info().attach("electron-message-focus-ring.json", {
      body: JSON.stringify({ ...look, engine, receipt, startup }, null, 2),
      contentType: "application/json",
    });
    await terminalControlsFlow(page, boundFolderId, boundFolderName);
  } finally {
    await native.cleanup();
  }
  const cleanup = native.diagnostics().cleanup;
  expect(cleanup.profileRemoved, "temporary private profile removed after Electron exit").toBe(true);
  expect(cleanup.exitConfirmed, "Electron process exit confirmed after bounded cleanup").toBe(true);
  expect(cleanup.issues, "bounded native cleanup recorded no issues").toEqual([]);
});
