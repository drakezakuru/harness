import { expect, test } from "@playwright/test";
import { openCycleDetails } from "./composer-launch";
import { saveNote } from "./composer-note";

// W045-12 (Q3) / W046-05: Send starts the task; a note is an explicit, separate action in the "+" menu.

test("Send with a task starts the cycle directly and posts no note thread", async ({ page }) => {
  await page.goto("/");
  const greeting = page.locator(".hc-greeting");
  await expect(greeting).toContainText("Hello! Where shall we start?");
  await expect(greeting).not.toContainText(/Good (morning|afternoon|evening)/);

  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("Check the README links");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.locator(".hc-feed .hc-user")).toContainText("Check the README links");
  await openCycleDetails(page);
  const status = page.getByRole("region", { name: "Cycle status" });
  await expect(status).toContainText("running");
  await expect(editor).toHaveValue("");
  await expect(page.getByRole("log")).toHaveCount(0); // no note thread, no "No agent was started"

  // Enter is the same action as Send (on a fresh page).
  await page.goto("/");
  await editor.fill("Second task via Enter");
  await editor.press("Enter");
  await expect(page.locator(".hc-feed .hc-user")).toContainText("Second task via Enter");
  await openCycleDetails(page);
  await expect(status).toContainText("running");
});

test("Note in the + menu saves the text locally without starting an agent", async ({ page }) => {
  await page.goto("/");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await page.getByTestId("composer-plus").click();
  await expect(page.locator(".hc-menu").getByRole("button", { name: "Note", exact: true })).toBeDisabled(); // nothing to save yet
  await page.keyboard.press("Escape");

  await saveNote(page, "Remember to review the docs");
  const history = page.getByRole("log");
  await expect(history).toContainText("Remember to review the docs");
  await expect(history).toContainText("No agent was started.");
  await expect(editor).toHaveValue("");
  await expect(editor).toBeFocused();
  await expect(page.getByRole("region", { name: "Cycle status" })).toHaveCount(0);
});

test("slash commands keep their own routes: /btw answers aside, /cycle starts the cycle", async ({ page }) => {
  await page.goto("/");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("/btw What changed?");
  await editor.press("Enter");
  await expect(page.getByRole("complementary", { name: "Side question (/btw)" })).toContainText("What changed?");
  await expect(page.getByRole("region", { name: "Cycle status" })).toHaveCount(0);
  await editor.press("Escape");
  await editor.fill("/cycle Tidy the changelog");
  await editor.press("Enter");
  await expect(page.locator(".hc-feed .hc-user")).toContainText("Tidy the changelog");
});
