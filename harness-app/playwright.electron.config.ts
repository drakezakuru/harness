import { defineConfig } from "@playwright/test";

// Native suite only. Does not run Vite preview or install a Playwright browser.
export default defineConfig({
  testDir: "./e2e-electron",
  outputDir: "./dist/e2e-electron-results",
  workers: 1,
  retries: 0,
  forbidOnly: true,
  timeout: 85_000,
  expect: { timeout: 12_000 },
  reporter: "list",
  // Do not record model payloads, native paths, credentials, or environment.
  use: { trace: "off", screenshot: "off", video: "off", actionTimeout: 8_000 },
  grepInvert: process.env.HARNESS_E2E_LIVE === "1" ? undefined : /@live\b/,
});
