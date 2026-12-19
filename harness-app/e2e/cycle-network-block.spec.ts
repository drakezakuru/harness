import { expect, test } from "@playwright/test";
import { openCycleDetails, startCycle } from "./composer-launch";

test("Header status pill is shown and fake/local cycle emits zero external requests", async ({ page, context, baseURL }) => {
  const origin = new URL(baseURL!).origin;
  const external: string[] = [];

  await context.route("**/*", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    if (req.method() === "GET" && url.origin === origin) {
      await route.continue();
    } else {
      external.push(`${req.method()} ${req.url()}`);
      await route.abort("blockedbyclient");
    }
  });

  await page.goto("/");
  await expect(page.locator(".hc-status-pill")).toBeVisible();

  await startCycle(page, "Verify zero network egress");
  await openCycleDetails(page);
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("running");

  expect(external).toEqual([]);
});
