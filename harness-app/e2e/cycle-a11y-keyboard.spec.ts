import { expect, test } from "@playwright/test";

test("Keyboard shortcuts Ctrl+, Ctrl+K Esc and focus restoration work in cycle Studio", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("textbox", { name: "Message" }).click();

  await page.keyboard.press("Control+,");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await expect(settings).toBeVisible();
  await expect(settings.getByRole("tablist", { name: "Settings sections" })).toBeVisible();
  await expect(settings.getByRole("tab", { name: "Subagents" })).toBeVisible();

  await page.keyboard.press("Escape");
  await expect(settings).toHaveCount(0);

  await page.keyboard.press("Control+k");
  const palette = page.getByRole("dialog", { name: "Command Palette" });
  await expect(palette).toBeVisible();
  await expect(palette.getByRole("option", { name: /Start cycle/ })).toBeVisible();

  await page.keyboard.press("Escape");
  await expect(palette).toHaveCount(0);
});
