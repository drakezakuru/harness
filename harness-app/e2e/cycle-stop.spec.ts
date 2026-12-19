import { expect, test } from "@playwright/test";
import { openCycleDetails } from "./composer-launch";

// W046-05: the Stop control is the composer's round button, which is ■ while the cycle runs.
test("Stop button transitions running cycle to stopped cleanly", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("textbox", { name: "Message", exact: true }).fill("Stop test cycle");
  await page.getByRole("textbox", { name: "Message", exact: true }).press("Enter");

  await openCycleDetails(page);
  const statusCard = page.getByRole("region", { name: "Cycle status" });
  await expect(statusCard).toContainText("running");

  await page.locator(".hc-send.hc-send-stop").click();
  await expect(statusCard).toContainText("stopped");
  await expect(statusCard.getByRole("heading", { level: 3 })).toContainText("Stopped");
  // The round arrow is back and the feed no longer shows the live «Working» line.
  await expect(page.locator(".hc-send")).toHaveAttribute("aria-label", "Send");
  await expect(page.locator(".hc-feed .hc-working")).toHaveCount(0);
});
