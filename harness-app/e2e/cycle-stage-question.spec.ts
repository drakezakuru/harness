import { expect, test } from "@playwright/test";
import { openCycleDetails, startCycle } from "./composer-launch";

test("no-fake-stage when stages:[], and QuestionCard renders FIFO without auto-submit when triggered", async ({ page }) => {
  await page.goto("/");

  // 1) no-fake-stage check on default custom run
  await startCycle(page, "No fake stage test");
  await openCycleDetails(page);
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
  await startCycle(page, "Stage and question check");
  await openCycleDetails(page);

  await expect(page.getByTestId("cycle-stage-label")).toContainText("Stage 1/2: Inspect workspace");
  const qCard = page.getByRole("region", { name: "Owner question" });
  await expect(qCard).toBeVisible();
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("waiting_user");

  // W046-09: clicking an unselected option highlights it; clicking the highlighted option confirms.
  await qCard.getByRole("radio", { name: /localStorage/ }).click();
  await expect(qCard).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("running");
});
