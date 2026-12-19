import { expect, test } from "@playwright/test";
import { openCycleDetails, openDiff, startCycle } from "./composer-launch";

test("Diff hunk steer sends compact STEER_HEADER reference into active cycle", async ({ page }) => {
  await page.goto("/");

  await startCycle(page, "Review diff hunks");
  await openCycleDetails(page);
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("running");

  await page.getByLabel("Local actions").click();
  await page.getByRole("button", { name: "Open example thread" }).click();
  await openDiff(page);

  const hunkBtn = page.getByRole("button", { name: /^Comment / }).first();
  await expect(hunkBtn).toBeVisible();
  await hunkBtn.click();

  const commentBox = page.getByRole("textbox", { name: /Hunk comment for/ });
  await commentBox.fill("Check error handling here");
  await commentBox.press("Enter");

  await openCycleDetails(page);
  await page.getByRole("button", { name: /Turn process/ }).click();
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("STEER_HEADER ref=");
});
