import type { Page } from "@playwright/test";

/**
 * W046-05: a cycle starts from the composer — the message is the goal and Enter launches
 * {text, approval, phase, budget} (contract 4). Replaces the retired Start cycle form.
 */
export async function startCycle(page: Page, goal: string) {
  const editor = page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
  await editor.fill(goal);
  await editor.press("Enter");
  await page.getByRole("region", { name: /^(Cycle status|Статус цикла)$/ }).waitFor();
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
