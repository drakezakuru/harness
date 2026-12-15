import type { Page } from "@playwright/test";

/**
 * W045-12 (Q3): Send with a task opens Start cycle. A plain local note — what
 * Send used to do — is the "Note" action in the Composer "+" menu.
 */
export const composerEditor = (page: Page) => page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
export async function saveNote(page: Page, text?: string) {
  if (text !== undefined) await composerEditor(page).fill(text);
  await page.locator(".hc-composer .hc-plus > summary").click();
  await page.locator(".hc-composer .hc-menu").getByRole("button", { name: /^(Note|Заметка)$/ }).click();
}
