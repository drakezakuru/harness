import { expect, test } from "@playwright/test";

test("Stop button transitions running cycle to stopped cleanly", async ({ page }) => {
  await page.goto("/");

  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  const startCard = page.getByRole("region", { name: "Cycle launch configuration" });
  await startCard.getByLabel("Goal").fill("Stop test cycle");
  await startCard.getByRole("button", { name: "Start", exact: true }).click();

  const statusCard = page.getByRole("region", { name: "Cycle status" });
  await expect(statusCard).toContainText("running");

  await statusCard.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(statusCard).toContainText("stopped");
  await expect(statusCard.getByRole("heading", { level: 3 })).toContainText("Stopped");
});
