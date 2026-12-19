import type { Page } from "@playwright/test";

/**
 * W046-05: Enter starts a cycle; a plain local note is the "Note" action in the Composer "+" menu.
 */
export const composerEditor = (page: Page) => page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
export async function saveNote(page: Page, text?: string) {
  if (text !== undefined) await composerEditor(page).fill(text);
  const note = page.locator(".hc-composer").getByRole("button", { name: /^(Note|Заметка)$/ });
  if (!(await note.isVisible().catch(() => false))) {
    await page.getByTestId("composer-plus").click();
  }
  await note.click();
}
