import { expect, test } from "@playwright/test";

test("Fake-core cycle flow: shows Fake core & Network denied, starts cycle, renders Status & Findings", async ({ page }) => {
  await page.goto("/");

  await expect(page.getByText("Fake core")).toBeVisible();
  await expect(page.getByText("Network: denied")).toBeVisible();

  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  const startCard = page.getByRole("region", { name: "Cycle launch configuration" });
  await startCard.getByLabel("Goal").fill("Audit configuration safety");
  await startCard.getByRole("button", { name: "Start", exact: true }).click();

  const statusCard = page.getByRole("region", { name: "Cycle status" });
  await expect(statusCard).toBeVisible();
  await expect(statusCard).toContainText("running");
  await expect(statusCard).toContainText("Fake ·");

  await expect(page.getByRole("region", { name: "Review findings" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Rewind timeline" })).toBeVisible();
});
