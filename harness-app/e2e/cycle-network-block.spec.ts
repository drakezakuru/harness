import { expect, test } from "@playwright/test";

test("Network denied badge is shown and fake/local cycle emits zero external requests", async ({ page, context, baseURL }) => {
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
  await expect(page.getByText("Network: denied")).toBeVisible();

  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  await page.getByLabel("Goal").fill("Verify zero network egress");
  await page.getByRole("button", { name: "Start", exact: true }).click();
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("running");

  expect(external).toEqual([]);
});
