import { expect, test } from "@playwright/test";

test("Slash command /cycle opens StartCard with prefilled goal and priority over quality shift", async ({ page }) => {
  await page.goto("/");

  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("/cycle Verify diff comments and work for 2 hours");
  await editor.press("Enter");

  const startCard = page.getByRole("region", { name: "Cycle launch configuration" });
  await expect(startCard).toBeVisible();
  await expect(startCard.getByLabel("Goal")).toHaveValue("Verify diff comments and work for 2 hours");
  await expect(page.getByRole("region", { name: "Cycle status" })).toHaveCount(0);
});
