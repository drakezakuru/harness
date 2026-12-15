import { expect, test, type Locator, type Page } from "@playwright/test";
import { saveNote } from "./composer-note";

test.beforeEach(async ({ context, baseURL }) => {
  const origin = new URL(baseURL!).origin;
  await context.route("**/*", route => {
    const url = new URL(route.request().url());
    return url.origin === origin && route.request().method() === "GET" && (url.pathname === "/" || url.pathname.startsWith("/assets/"))
      ? route.continue() : route.abort("blockedbyclient");
  });
  await context.routeWebSocket("**/*", socket => socket.close());
});

const editor = (page: Page) => page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
const transcript = (page: Page) => page.locator(".hc-transcript");
const jump = (page: Page) => page.getByRole("button", { name: /^(Jump to latest|К последним)$/ });
const gap = (page: Page) => transcript(page).evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight);
const wrappingText = "The review compares the current layout with the proposed changes. ".repeat(7);

async function send(page: Page, text: string) {
  await saveNote(page, text);
}
async function history(page: Page) {
  await page.goto("/");
  for (let i = 1; i <= 8; i++) await send(page, `Note ${i}. ${wrappingText}`);
  await expect(page.getByRole("log")).toContainText("No agent was started.");
}
async function readAt(row: Locator) {
  // Move the real scrollbar so a particular message starts at the first visible line.
  return row.evaluate(el => {
    const scroller = el.closest(".hc-transcript")!;
    scroller.scrollTop += el.getBoundingClientRect().top - scroller.getBoundingClientRect().top + 4;
  });
}
const offset = (row: Locator) => row.evaluate(el => el.getBoundingClientRect().top - el.closest(".hc-transcript")!.getBoundingClientRect().top);

// A real pending chunk: no mocked ResizeObserver, geometry, scroll events, or Markdown DOM.
test("follows the final line when a suspended Markdown reply replaces plain text", async ({ page }) => {
  await page.setViewportSize({ width: 440, height: 520 });
  let release!: () => void;
  const loaded = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/assets/MarkdownView-*.js", async route => { await loaded; await route.fallback(); });
  try {
    await page.goto("/");
    await send(page, Array(40).fill("Review this local paragraph.").join("\n"));
    await expect(page.locator(".hc-assistant .hc-plain")).toBeVisible();
    await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
  } finally { release(); }
  await expect(page.getByRole("log").getByText("Diff", { exact: true })).toBeVisible();
  await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
});

test("follows reflow at the end, but preserves the visible message when reading history", async ({ page }) => {
  await history(page);
  await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
  await page.setViewportSize({ width: 1280, height: 610 });
  await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
  await page.getByRole("button", { name: "Open right pane" }).click();
  await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
  await page.getByRole("button", { name: "Close right pane" }).click();
  const row = page.locator(".hc-user").filter({ hasText: "Note 5." });
  await readAt(row);
  await expect.poll(() => offset(row)).toBeCloseTo(-4, 0);
  await page.getByRole("button", { name: "Open right pane" }).click();
  await expect.poll(async () => Math.abs(await offset(row) + 4)).toBeLessThanOrEqual(2);
  await page.setViewportSize({ width: 1160, height: 620 });
  await expect.poll(async () => Math.abs(await offset(row) + 4)).toBeLessThanOrEqual(2);
  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("tab", { name: "Appearance" }).click();
  await page.getByRole("combobox", { name: "Interface language" }).selectOption("ru");
  await page.getByRole("button", { name: "Закрыть настройки" }).click();
  await expect(jump(page)).toHaveText("К последним");
  await expect.poll(async () => Math.abs(await offset(row) + 4)).toBeLessThanOrEqual(2);
  // Cross the desktop/compact boundary without remounting a thread.
  await page.getByRole("button", { name: "Закрыть правую панель" }).click();
  await page.setViewportSize({ width: 800, height: 600 });
  await expect.poll(async () => Math.abs(await offset(row) + 4)).toBeLessThanOrEqual(2);
  await transcript(page).focus();
  await page.keyboard.press("Tab");
  await expect(jump(page)).toBeFocused();
  await page.keyboard.press("Enter");
  await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
  await expect(transcript(page)).toBeFocused();
  await expect(jump(page)).toHaveCount(0);
});

test("resizing a passive card keeps the end pinned, not a reader above it", async ({ page }) => {
  await page.setViewportSize({ width: 1040, height: 560 });
  await page.goto("/");
  await page.getByLabel("Local actions", { exact: true }).click();
  await page.getByRole("button", { name: "Open example thread" }).click();
  const card = page.getByRole("article", { name: "Card: Review summary" });
  const frame = card.getByTitle("Review summary", { exact: true });
  await expect(frame).toHaveAttribute("sandbox", "");
  await expect(page.locator(".hc-markdown")).toBeVisible();
  await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
  // The production iframe reserves its height. Trigger a *real layout change* on its parent-side
  // box, without changing srcdoc, mocking dimensions, or invoking a resize callback ourselves.
  const before = await card.evaluate(el => el.getBoundingClientRect().height);
  await frame.evaluate(el => { el.style.height = "140px"; });
  await expect.poll(() => card.evaluate(el => el.getBoundingClientRect().height)).toBeGreaterThan(before + 30);
  await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
  await transcript(page).evaluate(el => { el.scrollTop -= 48; });
  await expect(jump(page)).toBeVisible();
  const top = await transcript(page).evaluate(el => el.scrollTop);
  await frame.evaluate(el => { el.style.height = "128px"; });
  await expect.poll(() => card.evaluate(el => el.getBoundingClientRect().height)).toBeLessThan(before + 40);
  await expect(jump(page)).toBeVisible();
  expect(await transcript(page).evaluate(el => el.scrollTop)).toBe(top);
  expect(await gap(page)).toBeGreaterThan(10);
});

test("an incoming reply does not move the reader; sending a new note resumes following", async ({ page }) => {
  await history(page);
  await send(page, "Wait for the reply while I read.");
  const row = page.locator(".hc-user").filter({ hasText: "Note 3." });
  await readAt(row);
  await expect.poll(() => offset(row)).toBeCloseTo(-4, 0);
  await expect(page.locator(".hc-working")).toHaveCount(0);
  await expect.poll(async () => Math.abs(await offset(row) + 4)).toBeLessThanOrEqual(2);
  expect(await gap(page)).toBeGreaterThan(200);
  await send(page, "Continue from here.");
  await expect.poll(() => gap(page)).toBeLessThanOrEqual(1);
  await expect(editor(page)).toBeFocused();
  await expect(jump(page)).toHaveCount(0);
});
