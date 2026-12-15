import { expect, test } from "@playwright/test";
import { saveNote } from "./composer-note";

// W045-12 (Q3): Send starts the task flow; a note is an explicit, separate action.

test("Send with a task opens Start cycle with the goal filled in and posts nothing", async ({ page }) => {
  await page.goto("/");
  const greeting = page.locator(".hc-greeting");
  await expect(greeting).toContainText("Hello.");
  await expect(greeting).toContainText("press Send");
  await expect(greeting).toContainText("+ → Note");
  await expect(greeting).not.toContainText(/Good (morning|afternoon|evening)/);

  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("Check the README links");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  const start = page.getByRole("region", { name: "Cycle launch configuration" });
  await expect(start).toBeVisible();
  await expect(start.getByLabel("Goal")).toHaveValue("Check the README links");
  await expect(editor).toHaveValue("");
  await expect(page.getByRole("log")).toHaveCount(0); // no note thread, no "No agent was started"

  // Enter is the same action as Send.
  await start.getByRole("button", { name: "Cancel", exact: true }).click();
  await editor.fill("Second task via Enter");
  await editor.press("Enter");
  await expect(start.getByLabel("Goal")).toHaveValue("Second task via Enter");
});

test("Note in the + menu saves the text locally without starting an agent", async ({ page }) => {
  await page.goto("/");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await page.locator(".hc-composer .hc-plus > summary").click();
  await expect(page.locator(".hc-menu").getByRole("button", { name: "Note", exact: true })).toBeDisabled(); // nothing to save yet
  await page.keyboard.press("Escape");

  await saveNote(page, "Remember to review the docs");
  const history = page.getByRole("log");
  await expect(history).toContainText("Remember to review the docs");
  await expect(history).toContainText("No agent was started.");
  await expect(editor).toHaveValue("");
  await expect(editor).toBeFocused();
  await expect(page.getByRole("region", { name: "Cycle launch configuration" })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Cycle status" })).toHaveCount(0);
});

test("slash commands keep their own routes: /btw answers aside, /cycle opens Start cycle", async ({ page }) => {
  await page.goto("/");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("/btw What changed?");
  await editor.press("Enter");
  await expect(page.getByRole("complementary", { name: "Side question (/btw)" })).toContainText("What changed?");
  await expect(page.getByRole("region", { name: "Cycle launch configuration" })).toHaveCount(0);
  await editor.fill("/cycle Tidy the changelog");
  await editor.press("Enter");
  await expect(page.getByRole("region", { name: "Cycle launch configuration" }).getByLabel("Goal")).toHaveValue("Tidy the changelog");
});
