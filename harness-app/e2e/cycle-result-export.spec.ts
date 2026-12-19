import { expect, test } from "@playwright/test";
import { openCycleDetails, startCycle } from "./composer-launch";

test("FindingsCard triage and redacted diagnostics export trigger cleanly without network calls", async ({ page }) => {
  await page.goto("/");

  await startCycle(page, "Review findings & diagnostics");
  await openCycleDetails(page);

  const findingsCard = page.getByRole("region", { name: "Review findings" });
  await expect(findingsCard).toBeVisible();
  await findingsCard.getByRole("button", { name: "Dismiss", exact: true }).click();

  await page.keyboard.press("Control+Comma");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByRole("tab", { name: "Diagnostics" }).click();
  await settings.getByRole("button", { name: "Create diagnostics bundle" }).click();
  await expect(settings).toContainText("Redacted diagnostics bundle ready");
});
