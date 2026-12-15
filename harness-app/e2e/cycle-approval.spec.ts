import { expect, test } from "@playwright/test";

test("4-scope PermissionCard supports Deny with refusal note and hides persistent scopes for high risk", async ({ page }) => {
  await page.goto("/");

  await page.evaluate(() => {
    window.sessionStorage.setItem(
      "sqwidix:fake_scenario",
      JSON.stringify({ emitPermission: true, permissionRisk: "high" }),
    );
  });
  await page.reload();

  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  await page.getByLabel("Goal").fill("Permission check");
  await page.getByRole("button", { name: "Start", exact: true }).click();

  const permCard = page.getByRole("region", { name: "Permission request" });
  await expect(permCard).toBeVisible();
  await expect(permCard.getByRole("button", { name: "Allow once" })).toBeVisible();
  await expect(permCard.getByRole("button", { name: "Allow session" })).toHaveCount(0);

  await permCard.getByLabel("Denial note").fill("Needs manual check first");
  await permCard.getByRole("button", { name: "Deny", exact: true }).click();

  await expect(permCard).toHaveCount(0);
  // The badge shows the presentation status ("Rejected by you"); data-state keeps the transport truth.
  await expect(page.getByRole("region", { name: "Cycle status" }).locator(".badge[data-state]")).toHaveAttribute("data-state", "running");
});
