import { expect, test, type Page } from "@playwright/test";
import type { QualityShift } from "../src/renderer/quality/shift";
import { saveNote } from "./composer-note";

const labels = {
  en: { actions: "Local actions", review: "Local QA review", palette: "Command Palette", editor: "Message",
    offer: "Start a local QA shift?", goal: "Objective", duration: "Duration (min)", generic: "Review this Studio workspace",
    start: "Start local QA", cancel: "Cancel", shift: "Local QA shift", active: "Local QA Active" },
  ru: { actions: "Локальные действия", review: "Локальная QA-проверка", palette: "Палитра команд", editor: "Сообщение",
    offer: "Начать локальную проверку?", goal: "Цель", duration: "Время (мин)", generic: "Проверить эту рабочую область Studio",
    start: "Начать локальную проверку", cancel: "Отмена", shift: "Локальная проверка", active: "Локальная проверка Идёт" },
};
type Language = keyof typeof labels;
type Launcher = "menu" | "palette";
const exact = (name: string) => ({ name, exact: true });
const note = "Existing local thread", draft = "Unsent first line\nНе отправлять этот черновик";
const objective = "Inspect visible controls";

// Browser-only renderer: no native bridge, service workers, backend requests or WebSockets.
// Apply to the whole context so a new tab cannot escape the same restriction.
test.use({ serviceWorkers: "block" });
test.beforeEach(async ({ context, baseURL }) => {
  const origin = new URL(baseURL!).origin;
  await context.route("**/*", async route => {
    const req = route.request(), url = new URL(req.url());
    if (req.method() === "GET" && url.origin === origin && (url.pathname === "/" || url.pathname.startsWith("/assets/"))) {
      return route.continue();
    }
    await route.abort("blockedbyclient");
    expect.soft(false, `Unexpected request: ${req.method()} ${url.origin}${url.pathname}`).toBe(true);
  });
  await context.routeWebSocket("**/*", ws => {
    ws.close();
    expect.soft(false, "A local QA launcher must not open a WebSocket").toBe(true);
  });
});

function checkpoint(page: Page): Promise<QualityShift | null> {
  return page.evaluate(() => JSON.parse(sessionStorage.getItem("harness.studio.quality-session.v1") ?? "null"));
}

async function openReview(page: Page, lang: Language, via: Launcher) {
  const l = labels[lang];
  if (via === "menu") {
    await page.getByLabel(l.actions, { exact: true }).click();
    const item = page.getByRole("button", exact(l.review));
    await expect(item).toBeInViewport();
    await item.click();
    await expect(item).toBeHidden();
  } else {
    await page.keyboard.press("Control+k");
    const palette = page.getByRole("dialog", exact(l.palette));
    const search = palette.getByRole("combobox"), option = palette.getByRole("option").filter({ has: page.getByText(l.review, { exact: true }) });
    await expect(search).toBeFocused();
    for (const query of ["QA", "работай 3 часа"]) {
      await search.fill(query);
      await expect(option).toBeInViewport();
    }
    if (lang === "ru") await option.click();
    else await search.press("Enter");
    await expect(palette).toBeHidden();
  }
}

test("compact Ctrl+K reveals an edited text-command proposal; a new text command can still replace it", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  const l = labels.en, editor = page.getByRole("textbox", exact(l.editor));
  const offer = page.getByRole("region", exact(l.offer)), shift = page.getByRole("region", exact(l.shift));
  const goal = offer.getByRole("textbox", exact(l.goal)), minutes = offer.getByRole("spinbutton", exact(l.duration));
  const inspector = page.getByRole("dialog", exact("Inspector"));

  await editor.fill("work 11 min: Review labels");
  await editor.press("Enter");
  await expect(goal).toHaveValue("Review labels");
  await expect(minutes).toHaveValue("11");
  await goal.fill("Inspect keyboard labels");
  await minutes.fill("17");
  await editor.fill(draft);
  expect(await checkpoint(page)).toBeNull();
  await page.getByRole("button", exact("Open right pane")).click();
  await expect(inspector).toBeVisible();
  await openReview(page, "en", "palette");
  await expect(inspector).toBeHidden();
  await expect(goal).toBeFocused();
  await expect(goal).toBeInViewport();
  await expect(goal).toHaveValue("Inspect keyboard labels");
  await expect(minutes).toHaveValue("17");
  await expect(editor).toHaveValue(draft);
  await expect(shift).toHaveCount(0);
  expect(await checkpoint(page)).toBeNull();

  // Unlike reopening a pending offer, an explicit *different* command should replace it.
  await editor.fill("work 8 min: Inspect contrast");
  await editor.press("Enter");
  await expect(goal).toBeFocused();
  await expect(goal).toHaveValue("Inspect contrast");
  await expect(minutes).toHaveValue("8");
  await expect(editor).toHaveValue("");
  await expect(shift).toHaveCount(0);
  expect(await checkpoint(page)).toBeNull();
  await offer.getByRole("button", exact(l.start)).click();
  await expect(shift.getByText("Inspect contrast", { exact: true })).toBeVisible();
  const started = await checkpoint(page);
  expect(started).toMatchObject({ status: "active", objective: "Inspect contrast" });
  expect(started!.deadline - started!.startedAt).toBe(8 * 60_000);
  await expect(page.getByRole("log")).toHaveCount(0);
});

test("equivalent text commands reset edits; compact Ctrl+K never arms Start or Stop", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  const l = labels.en, editor = page.getByRole("textbox", exact(l.editor));
  const offer = page.getByRole("region", exact(l.offer)), shift = page.getByRole("region", exact(l.shift));
  const goal = offer.getByRole("textbox", exact(l.goal)), minutes = offer.getByRole("spinbutton", exact(l.duration));
  const start = offer.getByRole("button", exact(l.start)), stop = shift.getByRole("button", exact("Stop local QA"));
  const toggle = shift.getByRole("button", exact(l.active));

  await editor.fill("work 1 hour: Review labels");
  await editor.press("Enter");
  await goal.fill("Manual edit");
  await minutes.fill("19");
  await editor.fill("work 60 min: Review labels"); // Same parsed parameters, different explicit request.
  await editor.press("Enter");
  // Record the pair together; a stale form should not mask the independent focus regression.
  expect.soft([await goal.inputValue(), await minutes.inputValue()]).toEqual(["Review labels", "60"]);

  await start.focus();
  await expect(start).toBeFocused();
  await openReview(page, "en", "palette");
  expect.soft(await goal.evaluate(el => el === document.activeElement), "Reveal from Start must focus the objective").toBe(true);
  await page.keyboard.press("Enter"); // Do not use goal.press(): that would move focus and hide the bug.
  expect(await checkpoint(page), "Enter after reveal must not start the shift").toBeNull();

  await start.click();
  await stop.focus();
  await expect(stop).toBeFocused();
  await openReview(page, "en", "palette");
  expect.soft(await toggle.evaluate(el => el === document.activeElement), "Reveal from Stop must focus the summary toggle").toBe(true);
  await page.keyboard.press("Enter");
  expect((await checkpoint(page))?.status, "Enter after reveal must not stop the shift").toBe("active");
});

for (const scenario of [
  { lang: "en", first: "menu", other: "palette", width: 1280, height: 800 },
  { lang: "ru", first: "palette", other: "menu", width: 390, height: 844 },
] as const) {
  const { lang, first, other, width, height } = scenario;
  test(`${lang} ${width}px: ${first} → ${other} preserves the draft, consent and the existing QA shift`, async ({ page }) => {
    const l = labels[lang];
    await page.setViewportSize({ width, height });
    await page.addInitScript(language => localStorage.setItem("harness.studio.language.v1", language), lang);
    await page.goto("/");
    const editor = page.getByRole("textbox", exact(l.editor)), history = page.getByRole("log");
    const offer = page.getByRole("region", exact(l.offer)), shift = page.getByRole("region", exact(l.shift));
    const goal = offer.getByRole("textbox", exact(l.goal)), minutes = offer.getByRole("spinbutton", exact(l.duration));
    const toggle = shift.getByRole("button", exact(l.active));
    // Exercise both modes: an existing transcript must not gain a row; an empty thread must not be created.
    if (lang === "en") {
      await saveNote(page, note);
      await expect(history).toContainText("No agent was started.");
    }
    const rowCount = lang === "en" ? await history.locator(":scope > *").count() : 0;
    await editor.fill(draft);
    const unchangedChat = async () => {
      await expect(editor).toHaveValue(draft);
      if (lang === "en") {
        await expect(history).toContainText(note);
        await expect(history.locator(":scope > *")).toHaveCount(rowCount);
      } else await expect(history).toHaveCount(0);
    };

    await test.step("Offer 180 minutes without starting; Cancel returns focus to the live opener", async () => {
      await openReview(page, lang, first);
      await expect(goal).toBeFocused();
      await expect(goal).toHaveValue(l.generic);
      await expect(minutes).toHaveValue("180");
      await goal.press("Enter"); // Activating a launcher or editing a field is not consent.
      await expect(offer.getByRole("button", exact(l.start))).toBeEnabled();
      await expect(shift).toHaveCount(0);
      expect(await checkpoint(page)).toBeNull();
      await unchangedChat();
      await offer.getByRole("button", exact(l.cancel)).click();
      await expect(offer).toHaveCount(0);
      await expect(first === "menu" ? page.getByLabel(l.actions, { exact: true }) : editor).toBeFocused();
      expect(await checkpoint(page)).toBeNull();
    });

    await test.step("Switch launcher with edited proposal; only an explicit Start launches it", async () => {
      // A compact inspector makes the composer inert. Ctrl+K must bring the actual proposal to the front.
      if (lang === "ru") {
        await page.getByRole("button", exact("Открыть правую панель")).click();
        await expect(page.getByRole("dialog", exact("Инспектор"))).toBeVisible();
      }
      await openReview(page, lang, first);
      await expect(goal).toBeFocused();
      await expect(goal).toBeInViewport();
      await goal.fill(objective);
      await minutes.fill("37");
      await openReview(page, lang, other);
      await expect(goal).toHaveValue(objective);
      await expect(minutes).toHaveValue("37");
      expect(await checkpoint(page)).toBeNull();
      await unchangedChat();
      await offer.getByRole("button", exact(l.start)).click();
      await expect(toggle).toBeVisible();
      await expect(offer).toHaveCount(0);
    });

    await test.step("Both launchers reveal the same active review instead of replacing it", async () => {
      await expect.poll(async () => (await checkpoint(page))?.passes).toBe(1);
      const original = (await checkpoint(page))!;
      expect(original).toMatchObject({ status: "active", objective });
      expect(original.deadline - original.startedAt).toBe(37 * 60_000);
      for (const via of [other, first]) {
        if ((await toggle.getAttribute("aria-expanded")) === "true") await toggle.click();
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await openReview(page, lang, via);
        await expect(toggle).toHaveAttribute("aria-expanded", "true");
        await expect(shift.getByText(objective, { exact: true })).toBeVisible();
        await expect(offer).toHaveCount(0);
        // The normal once-per-second clock can advance; identity, deadline and evidence cannot change.
        expect(await checkpoint(page)).toEqual({ ...original, updatedAt: expect.any(Number) });
        await unchangedChat();
      }
    });
  });
}
