import { _electron, expect, test } from "@playwright/test";
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const appDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(import.meta.url);
const fromTest = createRequire(require.resolve("@playwright/test/package.json"));
const fromPlaywright = createRequire(fromTest.resolve("playwright/package.json"));
const loader = join(dirname(fromPlaywright.resolve("playwright-core/package.json")), "lib", "server", "electron", "loader.js");

test("Sqwidix reopens a v0.0.3 Electron userData directory without moving session files", async () => {
  test.skip(process.platform !== "linux", "The release's legacy profile fixture targets Linux");
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-native-upgrade-"));
  try {
    const env: Record<string, string> = {};
    for (const name of ["PATH", "DISPLAY", "XAUTHORITY", "LANG", "LC_ALL"]) {
      const value = process.env[name];
      if (value) env[name] = value;
    }
    for (const [name, leaf] of Object.entries({
      HOME: "home", USERPROFILE: "home", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache",
      XDG_DATA_HOME: "data", XDG_STATE_HOME: "state", XDG_RUNTIME_DIR: "run", TMPDIR: "tmp",
    })) {
      const path = env[name] = join(root, leaf);
      await mkdir(path, { recursive: true, mode: 0o700 });
    }
    const legacy = join(root, "config", "Harness Desktop");
    const current = join(root, "config", "Sqwidix");
    const session = join(legacy, "sessions", "legacy-session");
    const project = join(root, "project");
    const id = "11111111-1111-4111-8111-111111111111";
    const store = { folders: [{ id, name: "Legacy fixture", path: project }],
      modelProfile: { baseUrl: "https://fixture.invalid/v1", model: "legacy-fixture", keyFile: join(root, "not-opened.key") } };
    await mkdir(project, { mode: 0o700 });
    await mkdir(session, { recursive: true, mode: 0o700 });
    await writeFile(join(legacy, "shell.json"), JSON.stringify(store), { mode: 0o600 });
    await writeFile(join(session, "checkpoint.json"), '{"step":3}', { mode: 0o600 });

    // No engine operation is needed to read the native profile and folders.
    env.SQWIDIX_CLI = process.env.SQWIDIX_CLI ?? process.env.HARNESS_CLI ?? "/bin/false";
    const app = await _electron.launch({
      executablePath: process.env.SQWIDIX_E2E_ELECTRON ?? process.env.HARNESS_E2E_ELECTRON ?? require("electron") as string,
      args: ["-r", loader, "--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", appDir], cwd: appDir, env,
      chromiumSandbox: true, timeout: 20_000,
    });
    try {
      expect(await app.evaluate(({ app }) => [app.name, app.getPath("userData")])).toEqual(["Sqwidix", current]);
      const page = await app.firstWindow();
      await expect(page).toHaveTitle("Sqwidix — Workspace");
      await expect(page.getByRole("button", { name: "Legacy fixture", exact: true })).toBeVisible();
      expect(await page.evaluate(() => window.harnessDesktop.rpc({ type: "folder.list" })))
        .toEqual({ ok: true, data: [{ id, name: "Legacy fixture" }] });
      expect(await page.evaluate(() => window.harnessDesktop.rpc({ type: "invoke", op: "model.get" })))
        .toMatchObject({ ok: true, data: { frames: [{ type: "model.get", baseUrl: store.modelProfile.baseUrl,
          model: store.modelProfile.model, hasKeyFile: true, keyFileName: "not-opened.key" }] } });
    } finally {
      await app.close();
    }
    expect(await readFile(join(legacy, "shell.json"), "utf8")).toBe(JSON.stringify(store));
    expect(await readFile(join(session, "checkpoint.json"), "utf8")).toBe('{"step":3}');
    await expect(readFile(join(current, "shell.json"))).rejects.toMatchObject({ code: "ENOENT" });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
