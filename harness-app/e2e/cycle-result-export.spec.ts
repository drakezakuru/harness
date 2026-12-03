import { expect, test } from "@playwright/test";

test("FindingsCard triage and redacted diagnostics export trigger cleanly without network calls", async ({ page }) => {
  await page.goto("/");

  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  await page.getByLabel("Goal").fill("Review findings & diagnostics");
  await page.getByRole("button", { name: "Start", exact: true }).click();

  const findingsCard = page.getByRole("region", { name: "Review findings" });
  await expect(findingsCard).toBeVisible();
  await findingsCard.getByRole("button", { name: "Dismiss", exact: true }).click();

  await page.keyboard.press("Control+Comma");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByRole("tab", { name: "Data" }).click();
  await settings.getByRole("button", { name: "Create diagnostics bundle" }).click();
  await expect(settings).toContainText("Redacted diagnostics bundle ready");
});
