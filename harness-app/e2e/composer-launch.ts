import type { Page } from "@playwright/test";

/**
 * W046-05: a cycle starts from the composer — the message is the goal and Enter launches
 * {text, approval, phase, budget} (contract 4). Replaces the retired Start cycle form.
 */
export async function startCycle(page: Page, goal: string) {
  const editor = page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
  await editor.fill(goal);
  await editor.press("Enter");
  await page.locator(".hc-feed").waitFor();
}

/**
 * W046-08 / W046-12: cycle status, rail, X-Ray, findings and rewind live in the right pane.
 * Opens the Cycle tab in `CycleRightPane` via the header pane toggle (or `Cycle details` menu).
 */
export async function openCycleDetails(page: Page) {
  const status = page.getByRole("region", { name: /^(Cycle status|Статус цикла)$/ });
  if (await status.isVisible().catch(() => false)) return;
  const openPane = page.getByRole("button", { name: /^(Open right pane|Открыть правую панель)$/ });
  const headerBtn = page.getByRole("button", { name: /^(Open cycle details|Открыть детали цикла)$/ });
  if (await openPane.isVisible().catch(() => false)) {
    await openPane.click();
  } else if (await headerBtn.isVisible().catch(() => false)) {
    await headerBtn.click();
  } else {
    await page.getByRole("button", { name: /^(Task menu|Меню задачи)$/ }).click();
    await page.getByRole("menu", { name: /^(Task menu|Меню задачи)$/ })
      .getByRole("button", { name: /^(Cycle details|Детали цикла)$/ }).click();
  }
  await status.waitFor();
}

/**
 * Opens the Diff tab through the task menu (`···` → «View change preview» / «Предпросмотр изменений»).
 * The old «Diff (N)» launcher button is gone with the header tools.
 */
export async function openDiff(page: Page, lang: "en" | "ru" = "en") {
  await page.getByRole("button", { name: lang === "ru" ? "Меню задачи" : "Task menu", exact: true }).click();
  await page.getByRole("menu", { name: lang === "ru" ? "Меню задачи" : "Task menu", exact: true })
    .getByRole("button", { name: lang === "ru" ? "Предпросмотр изменений" : "View change preview", exact: true }).click();
}
