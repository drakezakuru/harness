import { expect, test } from "@playwright/test";
import { openCycleDetails, startCycle } from "./composer-launch";

test("Permission card: Deny with a refusal note, persistent scopes hidden for high risk", async ({ page }) => {
  await page.goto("/");

  await page.evaluate(() => {
    window.sessionStorage.setItem(
      "sqwidix:fake_scenario",
      JSON.stringify({ emitPermission: true, permissionRisk: "high" }),
    );
  });
  await page.reload();

  await startCycle(page, "Permission check");

  // W046-09: the request is a decision card — numbered options, «Запретить / Разрешить», Esc = deny.
  const permCard = page.getByRole("region", { name: "Permission request" });
  await expect(permCard).toBeVisible();
  await expect(permCard.getByRole("radio", { name: /^1\. Allow$/ })).toBeVisible();
  // Persistent scopes stay hidden for high-risk actions: only Allow and Deny are offered.
  await expect(permCard.getByRole("radio")).toHaveCount(3); // Allow, Deny and the «what to do instead» row
  await expect(permCard.getByRole("radio", { name: /session/i })).toHaveCount(0);
  await expect(permCard.getByRole("radio", { name: /project/i })).toHaveCount(0);
  // Esc is the refusal.
  await expect(permCard.getByRole("button", { name: "Deny", exact: true })).toBeVisible();

  // «What to do instead…» is a denial with the note — never an approval.
  await permCard.getByRole("textbox", { name: /instead/i }).fill("Needs manual check first");
  await permCard.getByRole("textbox", { name: /instead/i }).press("Enter");

  await expect(permCard).toHaveCount(0);
  // The badge shows the presentation status ("Rejected by you"); data-state keeps the transport truth.
  await openCycleDetails(page);
  await expect(page.getByRole("region", { name: "Cycle status" }).locator(".badge[data-state]")).toHaveAttribute("data-state", "running");
});
