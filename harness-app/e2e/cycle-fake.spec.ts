import { expect, test } from "@playwright/test";
import { openCycleDetails } from "./composer-launch";

// W046-05 / W046-08 / W046-12: engine/network status lives in the header pill; status, findings and rewind live in the right pane.
test("Fake-core cycle flow: shows header engine pill, starts cycle, renders Status & Findings in right pane", async ({ page }) => {
  await page.goto("/");

  await expect(page.locator(".hc-status-pill")).toBeVisible();
  await expect(page.locator(".hc-status-pill")).toContainText(/Local core|simulation/i);

  await page.getByRole("textbox", { name: "Message", exact: true }).fill("Audit configuration safety");
  await page.getByRole("textbox", { name: "Message", exact: true }).press("Enter");

  // The goal is the first bubble of the borderless feed.
  await expect(page.locator(".hc-feed .hc-user")).toContainText("Audit configuration safety");

  await openCycleDetails(page);
  const statusCard = page.getByRole("region", { name: "Cycle status" });
  await expect(statusCard).toBeVisible();
  await expect(statusCard).toContainText("running");
  await expect(statusCard).toContainText("Fake ·");

  await expect(page.getByRole("region", { name: "Review findings" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Rewind timeline" })).toBeVisible();
});
