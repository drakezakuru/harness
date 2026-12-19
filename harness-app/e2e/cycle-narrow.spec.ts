import { expect, test } from "@playwright/test";
import { openCycleDetails } from "./composer-launch";

// W046-06: the composer is the launch surface; it must stay usable on a phone-sized window.
test("Narrow viewports 360px and 320px keep Cycle UI usable without horizontal overflow", async ({ page }) => {
  for (const width of [360, 320]) {
    await page.setViewportSize({ width, height: 720 });
    await page.goto("/");
    const editor = page.getByRole("textbox", { name: "Message", exact: true });
    await expect(editor).toBeVisible();
    const overflow = () => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(await overflow(), `${width}px`).toBeLessThanOrEqual(4);

    await editor.fill(`Narrow viewport check ${width}`);
    await editor.press("Enter");
    await expect(page.locator(".hc-feed")).toBeVisible();
    expect(await overflow(), `${width}px with a running cycle`).toBeLessThanOrEqual(4);
    // Stop stays reachable at this width.
    await page.locator(".hc-send.hc-send-stop").click();
    await openCycleDetails(page);
    const status = page.getByRole("region", { name: "Cycle status" });
    await expect(status).toBeVisible();
    await expect(status.locator(".badge[data-state]")).toHaveText("stopped");
  }
});
