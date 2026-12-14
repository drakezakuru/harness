import { expect, test } from "@playwright/test";

test("a side question is ephemeral and Escape dismisses it", async ({ page }) => {
  await page.goto("/");
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await input.fill("/btw What is next?");
  await input.press("Enter");
  const answer = page.getByRole("complementary", { name: "Side question (/btw)" });
  await expect(answer).toContainText("What is next?");
  await expect(input).toBeEmpty();
  await input.press("Escape");
  await expect(answer).toHaveCount(0);
  await expect(page.getByRole("log").filter({ hasText: "What is next?" })).toHaveCount(0);
});
