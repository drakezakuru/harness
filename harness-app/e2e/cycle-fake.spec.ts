import { expect, test } from "@playwright/test";

// W046-05: the fake-core flow starts from the composer (Enter), not from a form.
test("Fake-core cycle flow: shows Fake core & Network denied, starts cycle, renders Status & Findings", async ({ page }) => {
  await page.goto("/");

  await expect(page.getByText("Fake core")).toBeVisible();
  await expect(page.getByText("Network: denied")).toBeVisible();

  await page.getByRole("textbox", { name: "Message", exact: true }).fill("Audit configuration safety");
  await page.getByRole("textbox", { name: "Message", exact: true }).press("Enter");

  const statusCard = page.getByRole("region", { name: "Cycle status" });
  await expect(statusCard).toBeVisible();
  await expect(statusCard).toContainText("running");
  await expect(statusCard).toContainText("Fake ·");
  // The goal is the first bubble of the borderless feed.
  await expect(page.locator(".hc-feed .hc-user")).toContainText("Audit configuration safety");

  await expect(page.getByRole("region", { name: "Review findings" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Rewind timeline" })).toBeVisible();
});
