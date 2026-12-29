import { expect, test, type Page } from "@playwright/test";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { openCycleDetails } from "../e2e/composer-launch";
import { expectVisibleKeyboardFocusRing } from "../e2e/focus-ring";
import {
  FIRST_FIVE_CLEANUP_SCHEMA,
  FIRST_FIVE_DIAGNOSTICS_SCHEMA,
  FIRST_FIVE_FOLDER_BINDING_SCHEMA,
  FIRST_FIVE_NATIVE_SCHEMA,
  FIRST_FIVE_TRUST_SCHEMA,
  FIRST_FIVE_WORKSPACE_PROOF_SCHEMA,
  launchTrustedFirstFiveNative,
  type FirstFiveCleanupReport,
} from "./support/first-five-launch";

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
  const native = await launchTrustedFirstFiveNative({ appDirectory: appDir });
  let primaryFailure: unknown;
  let cleanupReport: FirstFiveCleanupReport | undefined;
  try {
    const { page } = native;
    const message = editor(page);
    await expect(message).toBeVisible({ timeout: 15_000 });
    expect(native.schema, "shared first-five native fixture schema").toBe(FIRST_FIVE_NATIVE_SCHEMA);
    expect(native.harnessApp, "first-party Electron application handle").toBe(native.app);
    expect(native.page, "real production renderer page").toBe(page);

    // Typed runtime proofs from the shared launcher, never sanitized display strings.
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
    });
    expect(diagnostics.app.eventCapacity, "bounded event recorder capacity").toBeGreaterThan(0);

    const workspaceProof = diagnostics.workspace;
    expect(workspaceProof.schema, "workspace proof schema").toBe(FIRST_FIVE_WORKSPACE_PROOF_SCHEMA);
    expect(workspaceProof, "measured private project, git and CLI proof").toMatchObject({
      rootPrivate: true,
      workspaceCanonical: true,
      workspacePrivate: true,
      gitInitialized: true,
      gitWorkTreeVerified: true,
      cliExecutableVerified: true,
      cliCanonicalVerified: true,
      cliNotFalse: true,
      cliWrapperVerified: true,
      pythonExecutableVerified: true,
      profilePrivate: true,
      observed: true,
    });
    expect(workspaceProof.rootMode, "private root mode").toBe(0o700);
    expect(workspaceProof.cliMode, "prepared CLI executable mode").toBe(0o700);
    expect(diagnostics.project, "project proof booleans").toMatchObject({
      workspaceObserved: true,
      cliExecutableVerified: true,
      cliCanonicalVerified: true,
      cliNotFalse: true,
      cliWrapperVerified: true,
      pythonExecutableVerified: true,
      gitInitialized: true,
      gitWorkTreeVerified: true,
      profilePrivate: true,
      workspaceCanonical: true,
    });
    expect(diagnostics.cli, "prepared CLI runtime proof").toMatchObject({
      executableVerified: true,
      canonicalVerified: true,
      notFalse: true,
      wrapperVerified: true,
      pythonExecutableVerified: true,
    });
    expect(diagnostics.git, "real git workspace proof").toMatchObject({ initialized: true, workTreeVerified: true });
    expect(diagnostics.profile.private, "private profile directories").toBe(true);

    const trust = native.trust;
    expect(trust, "real CLI trust verification proof").not.toBeNull();
    if (!trust) throw new Error("first-five native fixture did not return a CLI trust proof");
    expect(trust.schema, "trust proof schema").toBe(FIRST_FIVE_TRUST_SCHEMA);
    expect(diagnostics.trust, "diagnostics carry the same trust proof").toEqual(trust);
    expect(trust, "real private CLI trust verification result").toMatchObject({
      invoked: true,
      exitCode: 0,
      cliCommandCompleted: true,
      decisionParsed: true,
      allowed: true,
      trusted: true,
      workspaceMatches: true,
      targetMatches: true,
      scopeMatches: true,
      resultMatches: true,
      storePathMatches: true,
      storeModeMatches: true,
      storeFileOwnerMatches: true,
      storeDirectoryCompatible: true,
      storeDirectoryOwnerMatches: true,
      storeDirectoryNotSymlink: true,
      storeDirectoryNoGroupWorldWrite: true,
      storeDirectoryContainedInPrivateRoot: true,
      storeDirectoryContainedInPrivateHome: true,
      storeContainsWorkspace: true,
      storeObserved: true,
      verified: true,
    });
    expect(trust.observed, "actual CLI/store trust observations").toMatchObject({
      cliCommandCompleted: true,
      decisionParsed: true,
      allowed: true,
      trusted: true,
      workspaceMatches: true,
      targetMatches: true,
      scopeMatches: true,
      resultMatches: true,
      storePathMatches: true,
      storeFileObserved: true,
      storeRegularFile: true,
      storeFileOwnerObserved: true,
      storeFileOwnerMatches: true,
      storeModeObserved: true,
      storeModeMatches: true,
      storeDirectoryObserved: true,
      storeDirectoryIsDirectory: true,
      storeDirectoryNotSymlink: true,
      storeDirectoryModeObserved: true,
      storeDirectoryOwnerObserved: true,
      storeDirectoryOwnerMatches: true,
      storeDirectoryNoGroupWorldWrite: true,
      storeDirectoryContainedInPrivateRoot: true,
      storeDirectoryContainedInPrivateHome: true,
      storePrivateRootVerified: true,
      storePrivateHomeVerified: true,
      storeDirectoryCompatible: true,
      storeContainsWorkspace: true,
      storeObserved: true,
    });
    expect(trust.store, "trusted.toml store proof").toMatchObject({
      expectedMode: 0o600,
      expectedDirectoryMode: 0o700,
      exists: true,
      regularFile: true,
      fileOwnerObserved: true,
      fileOwnerMatches: true,
      mode: 0o600,
      modeMatches: true,
      directoryExists: true,
      directoryIsDirectory: true,
      directoryNotSymlink: true,
      directoryObserved: true,
      directoryOwnerObserved: true,
      directoryOwnerMatches: true,
      directoryNoGroupWorldWrite: true,
      directoryContainedInPrivateRoot: true,
      directoryContainedInPrivateHome: true,
      privateRootVerified: true,
      privateHomeVerified: true,
      directoryCompatible: true,
      parsed: true,
      containsWorkspace: true,
      observed: true,
    });
    expect(trust.storeMode, "trusted.toml mode").toBe(0o600);
    // Exact 0o700 directory observation is preserved and distinct from the private-directory compatibility
    // predicate: an existing private profile directory may legitimately be 0o755 without group/world write.
    expect(typeof trust.storeDirectoryMode, "observed trust directory mode").toBe("number");
    expect(trust.storeDirectoryModeMatches, "exact 0700 observation preserved").toBe(trust.storeDirectoryMode === 0o700);
    expect(trust.store.directoryModeMatches, "nested exact 0700 observation matches").toBe(trust.storeDirectoryModeMatches);
    expect(trust.store.directoryCompatible, "trust directory secure compatibility matches top level").toBe(trust.storeDirectoryCompatible);
    expect(trust.storeDirectoryCompatible, "trust directory has owner, containment, no symlink and no group/world write").toBe(true);

    const binding = native.binding;
    expect(binding, "real native folder binding proof").not.toBeNull();
    if (!binding) throw new Error("first-five native fixture did not bind the private project folder");
    expect(binding.schema, "folder binding proof schema").toBe(FIRST_FIVE_FOLDER_BINDING_SCHEMA);
    expect(diagnostics.binding, "diagnostics carry the same folder binding proof").toEqual(binding);
    expect(diagnostics.folder, "diagnostics expose the folder binding proof").toEqual(binding);
    expect(binding, "measured real folder.choose/list/store binding").toMatchObject({
      workspaceMatches: true,
      folderListContains: true,
      folderListNameMatches: true,
      reloaded: true,
      verified: true,
      workspaceName: "project",
      folderName: "project",
    });
    expect(binding.folderId, "bound private project folder id").toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
    expect(binding.workspace, "bound workspace matches the native private workspace").toBe(native.workspace);
    expect(native.workspaceName, "private project workspace name").toBe("project");
    expect(native.folderId, "native folderId getter after bind").toBe(binding.folderId);
    expect(native.folderName, "native folderName getter after bind").toBe(binding.folderName);
    expect(native.folder, "native folder DTO after bind").toEqual(binding.folder);
    expect(native.folder).toEqual({ id: binding.folderId, name: binding.folderName });
    expect(binding.folder).toEqual({ id: binding.folderId, name: binding.folderName });
    expect(binding.folders, "folder.list contains the private bound folder").toEqual([binding.folder]);
    expect(native.folders, "native folder list after bind").toEqual(binding.folders);
    expect(binding.store, "persisted shell.json folder store proof").toMatchObject({
      observed: true,
      fileVerified: true,
      mode: 0o600,
      modeMatches: true,
      folderRecordFound: true,
      folderIdMatches: true,
      folderNameMatches: true,
      folderPathMatches: true,
    });

    const renderer = await page.evaluate(async () => {
      const api = (window as Window & { harnessDesktop?: { rpc?: (request: unknown) => Promise<unknown> } }).harnessDesktop;
      const bridgeReady = typeof api?.rpc === "function";
      let appInfo: unknown = null;
      if (api && typeof api.rpc === "function") appInfo = await api.rpc({ type: "app.info" });
      return {
        protocol: location.protocol,
        bridgeReady,
        nodeGlobalsHidden: !Reflect.has(globalThis, "require") && !Reflect.has(globalThis, "process"),
        userAgent: navigator.userAgent,
        appInfo,
      };
    });
    expect(renderer.protocol, "real Electron renderer is loaded through file://").toBe("file:");
    expect(renderer.bridgeReady, "sandboxed preload bridge is available").toBe(true);
    expect(renderer.nodeGlobalsHidden, "renderer has no Node globals").toBe(true);
    expect(renderer.userAgent, "renderer reports the actual Electron runtime").toMatch(/Electron\/\d+\.\d+\.\d+/);
    expect(renderer.appInfo, "real preload bridge app.info succeeds").toMatchObject({
      ok: true, data: { profile: "missing", operations: expect.any(Array) },
    });

    // The renderer resolves its bound folder through the async folder.list effect after reload; wait on the
    // live DOM rather than a launch-time snapshot.
    await expect(page.locator(".hc-composer-proj .hc-folder"), "composer project picker shows the bound project").toHaveText(binding.folderName);

    const look = await expectVisibleKeyboardFocusRing(page, message);
    await test.info().attach("electron-message-focus-ring.json", {
      body: JSON.stringify({ ...look, diagnostics, workspaceProof, trust, binding }, null, 2),
      contentType: "application/json",
    });
    await terminalControlsFlow(page, binding.folderId, binding.folderName);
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
  const finalCleanup = native.diagnostics().cleanup;
  expect(finalCleanup.profileRemoved, "native diagnostics confirm profile removal").toBe(true);
  expect(finalCleanup.exitConfirmed, "native diagnostics confirm Electron exit").toBe(true);
  expect(finalCleanup.issues, "native diagnostics preserve cleanup issues").toEqual([]);
  expect(finalCleanup, "native diagnostics carry the returned cleanup report").toEqual(cleanupReport);
});
