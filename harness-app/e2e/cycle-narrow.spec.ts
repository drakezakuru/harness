import { expect, test } from "@playwright/test";

test("Narrow viewports 360px and 320px keep Cycle UI usable without horizontal overflow", async ({ page }) => {
  for (const width of [360, 320]) {
    await page.setViewportSize({ width, height: 720 });
    await page.goto("/");

    await page.getByRole("button", { name: "Cycle", exact: true }).click();
    const startCard = page.getByRole("region", { name: "Cycle launch configuration" });
    await startCard.getByLabel("Goal").fill(`Narrow viewport check ${width}`);
    await startCard.getByRole("button", { name: "Start", exact: true }).click();

    await expect(page.getByRole("region", { name: "Cycle status" })).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(4);
  }
});
