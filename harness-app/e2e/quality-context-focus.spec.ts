import { expect, test, type Page } from "@playwright/test";
import type { QualityShift } from "../src/renderer/quality/shift";
import { saveNote } from "./composer-note";

const thread = "Existing keyboard review";
const objective = "Inspect keyboard labels";
const minute = 60_000, noon = Date.UTC(2026, 10, 30, 12);
const exact = (name: string) => ({ name, exact: true });
const offer = (page: Page) => page.getByRole("region", exact("Start a local QA shift?"));
const shift = (page: Page) => page.getByRole("region", exact("Local QA shift"));
const checkpoint = (page: Page): Promise<QualityShift | null> =>
  page.evaluate(() => JSON.parse(sessionStorage.getItem("harness.studio.quality-session.v1") ?? "null"));

async function send(page: Page, text: string) {
  const editor = page.getByRole("textbox", exact("Message"));
  await editor.fill(text);
  await editor.press("Enter");
}

test.beforeEach(async ({ page }) => {
  await page.clock.install({ time: new Date(noon - minute) });
  await page.clock.pauseAt(new Date(noon));
  await page.goto("/");
  await saveNote(page, thread);
  await expect(page.getByRole("log")).toContainText(thread);
});

test("Ctrl+N from Start leaves the edited offer intact and Enter does not launch it", async ({ page }) => {
  await send(page, "work 10 min: Review labels");
  const card = offer(page), goal = card.getByRole("textbox", exact("Objective"));
  const duration = card.getByRole("spinbutton", exact("Duration (min)"));
  const start = card.getByRole("button", exact("Start local QA"));
  await goal.fill(objective);
  await duration.fill("17");
  const estimate = new Date(noon + 17 * minute).toISOString();
  await expect(card.locator("time")).toHaveAttribute("datetime", estimate);
  await page.clock.fastForward(minute); // A newly calculated estimate would now differ.
  await start.focus();
  await expect(start).toBeFocused();
  await page.keyboard.press("Control+n");
  await expect(page.getByRole("heading", exact("New task"))).toBeVisible();
  await expect(page.getByRole("log")).toHaveCount(0);
  expect(await checkpoint(page)).toBeNull();

  // Record the focus failure without skipping the actual, untargeted keystroke on RED.
  expect.soft(await start.evaluate(el => el === document.activeElement), "Start must lose focus on leaving the thread").toBe(false);
  await page.keyboard.press("Enter");
  expect(await checkpoint(page), "Enter on the new task must not start QA").toBeNull();
  await expect(shift(page)).toHaveCount(0);
  await expect(goal).toHaveValue(objective);
  await expect(duration).toHaveValue("17");
  await expect(card.locator("time")).toHaveAttribute("datetime", estimate);
});

test("selecting an existing thread from Stop leaves the same QA shift running after Enter", async ({ page }) => {
  await page.keyboard.press("Control+n");
  await expect(page.getByRole("heading", exact("New task"))).toBeVisible();
  await expect(page.getByRole("log")).toHaveCount(0);
  await send(page, `work 10 min: ${objective}`);
  await offer(page).getByRole("button", exact("Start local QA")).click();
  const card = shift(page), stop = card.getByRole("button", exact("Stop local QA"));
  const timer = card.getByRole("timer");
  const original = { status: "active", objective, startedAt: noon, deadline: noon + 10 * minute };
  expect(await checkpoint(page)).toMatchObject(original);
  await page.clock.fastForward(minute);
  await expect(timer).toHaveText("9:00 remaining");
  await stop.focus();
  await expect(stop).toBeFocused();
  // Wait for the lazy module, then let React's Suspense reveal timer run on
  // the paused clock without crossing a full second of the QA countdown.
  const chunk = page.waitForResponse(response => /\/CommandPalette-[^/]+\.js$/.test(new URL(response.url()).pathname) && response.ok());
  await page.keyboard.press("Control+k");
  await (await chunk).finished();
  await page.clock.runFor(400);
  const palette = page.getByRole("dialog", exact("Command Palette"));
  const search = palette.getByRole("combobox");
  await expect(search).toBeFocused();
  await search.fill(thread);
  await expect(palette.getByRole("option", exact(`${thread} Thread`))).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Enter"); // Choose the thread, not a QA command.
  await expect(palette).toBeHidden();
  await expect(page.getByRole("heading", exact(thread))).toBeVisible();
  await expect(page.getByRole("log")).toContainText(thread);
  expect(await checkpoint(page)).toMatchObject(original);

  expect.soft(await stop.evaluate(el => el === document.activeElement), "Palette must not restore Stop in the other thread").toBe(false);
  await page.keyboard.press("Enter"); // No locator here: it would supply its own focus.
  expect(await checkpoint(page), "Enter in the selected thread must not stop or restart QA").toMatchObject(original);
  await expect(card.getByText(objective, { exact: true })).toBeVisible();
  await expect(timer).toHaveText("9:00 remaining");
  await page.clock.fastForward(1_000);
  await expect(timer).toHaveText("8:59 remaining");
});
