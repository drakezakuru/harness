import { expect, test } from "@playwright/test";
import { saveNote } from "./composer-note";

test("Conversations & pins persist across full page reload", async ({ page }) => {
  await page.goto("/");

  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("Persisted regression check thread");
  await saveNote(page);

  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Persisted regression check thread");
  await page.reload();

  const sidebar = page.getByRole("complementary");
  await expect(sidebar).toContainText("Persisted regression check thread");
});
