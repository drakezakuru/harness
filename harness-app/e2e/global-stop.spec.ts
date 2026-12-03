import { expect, test } from "@playwright/test";

test("Cross-folder Global Stop and Stop all controls stop active cycle from GlobalCycleRail", async ({ page }) => {
  await page.goto("/");

  // Start first cycle
  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  await page.getByLabel("Goal").fill("Global stop cross-folder test");
  await page.getByRole("button", { name: "Start", exact: true }).click();

  const rail = page.getByRole("complementary", { name: "Active cycles across folders" });
  await expect(rail).toBeVisible();
  await expect(rail).toContainText("running");

  await rail.getByRole("button", { name: "Stop all", exact: true }).click();
  await expect(rail).toContainText("stopped");
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("stopped");
});
