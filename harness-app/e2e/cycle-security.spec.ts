import { expect, test } from "@playwright/test";

test("Renderer surface exposes no Node process/require or unsafe __TAURI__ globals", async ({ page }) => {
  await page.goto("/");

  const surface = await page.evaluate(() => {
    const w = window as unknown as Record<string, unknown>;
    return {
      hasProcess: typeof w["process"] !== "undefined",
      hasRequire: typeof w["require"] !== "undefined",
      hasGlobalTauri: typeof w["__TAURI__"] !== "undefined",
      hasTauriInternals: typeof w["__TAURI_INTERNALS__"] !== "undefined",
    };
  });

  expect(surface.hasProcess).toBe(false);
  expect(surface.hasRequire).toBe(false);
  expect(surface.hasGlobalTauri).toBe(false);
  expect(surface.hasTauriInternals).toBe(false);
});
