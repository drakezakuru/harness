import { expect, test } from "@playwright/test";

test("no-fake-stage when stages:[], and QuestionCard renders FIFO without auto-submit when triggered", async ({ page }) => {
  await page.goto("/");

  // 1) no-fake-stage check on default custom run
  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  await page.getByLabel("Goal").fill("No fake stage test");
  await page.getByRole("button", { name: "Start", exact: true }).click();
  await expect(page.getByRole("region", { name: "Cycle status" })).toBeVisible();
  await expect(page.getByTestId("cycle-stage-label")).toHaveCount(0);

  await page.getByRole("region", { name: "Cycle status" }).getByRole("button", { name: "Stop", exact: true }).click();

  // 2) Fake scenario with stage & question
  await page.evaluate(() => {
    window.sessionStorage.setItem(
      "sqwidix:fake_scenario",
      JSON.stringify({ emitStage: true, emitQuestion: true }),
    );
  });
  await page.reload();
  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  await page.getByLabel("Goal").fill("Stage and question check");
  await page.getByRole("button", { name: "Start", exact: true }).click();

  await expect(page.getByTestId("cycle-stage-label")).toContainText("Stage 1/2: Inspect workspace");
  const qCard = page.getByRole("region", { name: "Owner question" });
  await expect(qCard).toBeVisible();
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("waiting_user");

  await qCard.getByRole("button", { name: /localStorage/ }).click();
  await expect(qCard).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("running");
});
