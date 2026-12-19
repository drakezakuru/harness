import { expect, test } from "@playwright/test";
import { openCycleDetails, startCycle } from "./composer-launch";

test("Cross-folder Global Stop and Stop all controls stop active cycle from GlobalCycleRail", async ({ page }) => {
  await page.goto("/");

  // Start first cycle
  await startCycle(page, "Global stop cross-folder test");
  await openCycleDetails(page);

  const rail = page.getByRole("complementary", { name: "Active cycles across folders" });
  await expect(rail).toBeVisible();
  await expect(rail).toContainText("running");

  await rail.getByRole("button", { name: "Stop all", exact: true }).click();
  await expect(rail).toContainText("stopped");
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("stopped");
});
