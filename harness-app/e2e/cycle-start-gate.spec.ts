import { expect, test } from "@playwright/test";

test("Start gate: clicking Cycle opens StartCard without starting anything until Start is clicked", async ({ page }) => {
  await page.goto("/");

  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  const startCard = page.getByRole("region", { name: "Cycle launch configuration" });
  await expect(startCard).toBeVisible();
  await expect(page.getByRole("region", { name: "Cycle status" })).toHaveCount(0);

  const startBtn = startCard.getByRole("button", { name: "Start", exact: true });
  await expect(startBtn).toBeDisabled();

  await startCard.getByLabel("Goal").fill("Prepare release checks");
  await expect(startBtn).toBeEnabled();

  await startCard.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(startCard).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Cycle status" })).toHaveCount(0);
});
