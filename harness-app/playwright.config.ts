import { defineConfig } from "@playwright/test";

const host = "127.0.0.1";
const port = Number(process.env.HARNESS_E2E_PORT ?? 4179);
if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error("HARNESS_E2E_PORT must be an integer from 1024 to 65535");
const suffix = port === 4179 ? "" : `-${port}`;
const baseURL = `http://${host}:${port}`;
// Same renderer build as the desktop app, in a separate directory: do not
// replace a bundle being viewed by the user or reuse their preview server.
const vite = "node node_modules/vite/bin/vite.js";
const outDir = `dist/e2e-preview${suffix}`;

export default defineConfig({
  testDir: "./e2e",
  outputDir: `./dist/e2e-results${suffix}`,
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 20_000,
  expect: { timeout: 4_000 },
  reporter: "list",
  use: {
    baseURL,
    browserName: "chromium",
    headless: true,
    // W045-13: the UI language follows navigator.language (ru* → Russian). Specs assert
    // English copy, so the default locale is fixed; Russian specs opt in with test.use({ locale: "ru-RU" }).
    locale: "en-US",
    viewport: { width: 1280, height: 800 },
    reducedMotion: "reduce",
    serviceWorkers: "block",
    actionTimeout: 5_000,
    screenshot: "only-on-failure",
    // The trace DOM snapshotter runs scripts even inside passive srcdoc frames,
    // creating sandbox console errors not emitted by the production renderer.
    trace: { mode: "retain-on-failure", snapshots: false },
  },
  webServer: {
    command: `${vite} build --mode renderer --outDir ${outDir} && ${vite} preview --mode renderer --outDir ${outDir} --host ${host} --port ${port} --strictPort`,
    url: baseURL,
    reuseExistingServer: false,
    timeout: 45_000,
  },
});
