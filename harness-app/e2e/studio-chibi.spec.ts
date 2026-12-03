import { expect, test as base, type Locator, type Page } from "@playwright/test";

// Use Playwright's fresh, non-persistent Chromium context. A renderer-only build
// needs no bridge. Permit its own static assets, not remote calls or sockets.
const test = base.extend({
  page: async ({ page, context, baseURL }, use) => {
    const origin = new URL(baseURL!).origin, issues: string[] = [];
    page.on("pageerror", error => issues.push(`pageerror: ${error.message}`));
    page.on("console", msg => { if (["warning", "error"].includes(msg.type())) issues.push(`console.${msg.type()}: ${msg.text()}`); });
    await context.route("**/*", route => {
      const request = route.request(), url = new URL(request.url());
      if (request.method() === "GET" && url.origin === origin && (url.pathname === "/" || url.pathname.startsWith("/assets/"))) return route.continue();
      issues.push(`Unexpected ${request.method()} ${url.origin}${url.pathname}`);
      return route.abort("blockedbyclient");
    });
    await context.routeWebSocket("**/*", socket => { issues.push("Unexpected WebSocket"); socket.close(); });
    await use(page);
    expect(issues, "Companion must stay offline and emit no browser errors").toEqual([]);
  },
});

const labels = {
  en: { companion: "Sqwidix companion", message: "Message" },
  ru: { companion: "Талисман Sqwidix", message: "Сообщение" },
} as const;
type Lang = keyof typeof labels;
const companion = (page: Page, lang: Lang) => page.getByRole("button", { name: labels[lang].companion, exact: true });
const editor = (page: Page, lang: Lang) => page.getByRole("textbox", { name: labels[lang].message, exact: true });

async function openHome(page: Page, lang: Lang = "en") {
  if (lang === "ru") await page.addInitScript(() => localStorage.setItem("harness.studio.language.v1", "ru"));
  await page.goto("/");
  await expect(page.locator("html")).toHaveAttribute("lang", lang);
  await expect(editor(page, lang)).toBeVisible();
}

async function box(locator: Locator) {
  const rect = await locator.boundingBox();
  if (!rect) throw new Error(`Expected a rendered box for ${locator}`);
  return rect;
}

async function expectInside(sprite: Locator, stage: Locator) {
  const a = await box(sprite), b = await box(stage);
  expect(a.x).toBeGreaterThanOrEqual(b.x - 1);
  expect(a.y).toBeGreaterThanOrEqual(b.y - 1);
  expect(a.x + a.width).toBeLessThanOrEqual(b.x + b.width + 1);
  expect(a.y + a.height).toBeLessThanOrEqual(b.y + b.height + 1);
}

async function drag(page: Page, mascot: Locator, dx: number, dy: number) {
  const b = await box(mascot), x = b.x + b.width / 2, y = b.y + b.height / 2;
  await page.mouse.move(x, y);
  await page.mouse.down();
  try { await page.mouse.move(x + dx, y + dy, { steps: 5 }); }
  finally { await page.mouse.up(); }
}

async function expectAt(mascot: Locator, x: number, y: number) {
  await expect.poll(async () => {
    const b = await box(mascot);
    return Math.max(Math.abs(b.x - x), Math.abs(b.y - y));
  }, { message: "Expected the mascot to reach the requested screen position" }).toBeLessThanOrEqual(1);
}

// Check actual painted SVG eye geometry relative to the artwork, not a CSS
// variable: this also fails if the implementation tracks the mouse but the eyes don't move.
async function eyePosition(mascot: Locator) {
  return mascot.locator("[data-chibi-eyes]").evaluate(eyes => {
    const e = eyes.getBoundingClientRect(), art = eyes.closest("svg")!.getBoundingClientRect();
    return { x: e.x - art.x, y: e.y - art.y };
  });
}

// A hop can both start and finish between two Playwright assertions. Arm a
// frame sampler BEFORE the real input event; it observes only geometry, never
// InputEvent.data, keystrokes, clipboard, or textarea contents. The observation
// window also lets us distinguish one short hop from a continuous animation.
async function observeHop(mascot: Locator, enterInput: () => Promise<void>) {
  const probe = await mascot.locator(".hc-chibi-sprite").evaluateHandle(sprite => {
    const button = sprite.closest("button")!;
    const y = () => sprite.getBoundingClientRect().y - button.getBoundingClientRect().y;
    const result = new Promise<{ rise: number; travel: number; lateTravel: number; lostFocus: boolean }>(resolve => {
      document.addEventListener("input", () => {
        const baseline = y(), start = performance.now(), editor = document.activeElement;
        let rise = 0, travel = 0, lateTravel = 0, lostFocus = false;
        const blur = () => { lostFocus = true; };
        editor?.addEventListener("blur", blur, { once: true });
        function sample() {
          const dy = y() - baseline, elapsed = performance.now() - start;
          rise = Math.max(rise, -dy); travel = Math.max(travel, Math.abs(dy));
          if (elapsed >= 650) lateTravel = Math.max(lateTravel, Math.abs(dy));
          if (elapsed >= 900) {
            editor?.removeEventListener("blur", blur);
            resolve({ rise, travel, lateTravel, lostFocus });
          } else requestAnimationFrame(sample);
        }
        requestAnimationFrame(sample);
      }, { capture: true, once: true });
    });
    return { result };
  });
  try { await enterInput(); return await probe.evaluate(p => p.result); }
  finally { await probe.dispose(); }
}

test.use({ reducedMotion: "no-preference" });

for (const [lang, width, height] of [["en", 1280, 800], ["ru", 320, 568]] as const) {
  test(`fresh ${width}×${height} ${lang} home shows the Sqwidix brand and local SVG companion`, async ({ page }, info) => {
    await page.setViewportSize({ width, height });
    await openHome(page, lang);
    await page.screenshot({ path: info.outputPath(`home-${width}-${lang}.png`), animations: "disabled" });
    const greeting = page.getByRole("main").locator(".hc-greeting"), mascot = companion(page, lang);
    const stage = greeting.locator(".hc-chibi-stage"), input = editor(page, lang);
    await expect(greeting.getByText("Sqwidix", { exact: true })).toBeInViewport({ ratio: 1 });
    await expect(greeting.locator(".st-agent-face")).toHaveCount(0);
    await expect(mascot.locator("svg")).toBeVisible();
    await expect(mascot).toBeInViewport({ ratio: 1 });
    const start = await box(mascot);
    expect(Math.min(start.width, start.height), "usable drag target").toBeGreaterThanOrEqual(44);
    await expectInside(mascot, stage);
    const bounds = await box(stage);
    expect(bounds.y + bounds.height, "mascot cannot overlap the composer").toBeLessThanOrEqual((await box(input)).y);
    for (const surface of [page.locator("html"), page.locator(".hc-empty"), greeting]) {
      expect(await surface.evaluate(el => el.scrollWidth - el.clientWidth), "no horizontal overflow").toBeLessThanOrEqual(1);
    }
    expect(await page.locator("html").evaluate(el => el.scrollHeight - el.clientHeight), "only the chat may scroll").toBeLessThanOrEqual(1);
    if (width === 320) {
      await drag(page, mascot, bounds.width / 2, bounds.height / 2);
      await expect.poll(async () => (await box(mascot)).x - start.x).toBeGreaterThan(4);
      await expectInside(mascot, stage);
      await page.screenshot({ path: info.outputPath("dragged-320-ru.png"), animations: "disabled" });
      // Actions can legitimately fall below the small viewport, but must remain
      // reachable by scrolling the chat (not by moving the entire document).
      const actions = page.getByRole("group", { name: "Быстрые действия", exact: true });
      await page.locator(".hc-empty").hover();
      await page.mouse.wheel(0, height);
      await expect(actions.getByRole("button").last()).toBeInViewport({ ratio: 0.99 });
      expect(await page.evaluate(() => window.scrollY)).toBe(0);
    }
  });
}

test("eyes follow opposite pointer positions in the chat, without moving the button", async ({ page }) => {
  await openHome(page);
  const mascot = companion(page, "en"), home = await box(mascot);
  const chat = await box(page.locator(".hc-chat")), cx = home.x + home.width / 2, cy = home.y + home.height / 2;
  await page.mouse.move(cx, cy);
  const center = await eyePosition(mascot);
  await page.mouse.move(Math.max(chat.x + 5, cx - 110), cy - 90);
  await expect.poll(async () => (await eyePosition(mascot)).x).toBeLessThan(center.x - 0.5);
  await expect.poll(async () => (await eyePosition(mascot)).y).toBeLessThan(center.y - 0.5);
  await page.mouse.move(Math.min(chat.x + chat.width - 5, cx + 110), cy + 90);
  await expect.poll(async () => (await eyePosition(mascot)).x).toBeGreaterThan(center.x + 0.5);
  await expect.poll(async () => (await eyePosition(mascot)).y).toBeGreaterThan(center.y + 0.5);
  await expectAt(mascot, home.x, home.y);
});

test("real composer input produces a brief upward hop without taking focus or sending", async ({ page }) => {
  await openHome(page);
  const input = editor(page, "en"), mascot = companion(page, "en");
  await input.focus();
  const hop = await observeHop(mascot, () => page.keyboard.insertText("Local test draft"));
  expect(hop.rise, "visible lift relative to the stationary button").toBeGreaterThan(1);
  expect(hop.lateTravel, "hop settles within a fraction of a second").toBeLessThanOrEqual(0.5);
  expect(hop.lostFocus, "composer never blurred during the hop").toBe(false);
  await expect(input).toBeFocused();
  await expect(input).toHaveValue("Local test draft");
  const home = await box(mascot);
  await input.press("Home");
  await input.press("ArrowRight");
  expect(await input.evaluate(el => (el as HTMLTextAreaElement).selectionStart), "arrow keys still move the caret").toBe(1);
  await expectAt(mascot, home.x, home.y);
  await expect(page.getByRole("log")).toHaveCount(0);
});

test("typing in thread search does not animate the companion or change the composer", async ({ page }) => {
  await openHome(page);
  const input = editor(page, "en"), mascot = companion(page, "en");
  await page.getByRole("button", { name: "Search threads", exact: true }).click();
  const search = page.getByRole("searchbox", { name: "Filter threads", exact: true });
  await expect(search).toBeFocused();
  const hop = await observeHop(mascot, () => page.keyboard.insertText("Find a fixture thread"));
  expect(hop.travel, "outside input is not a composer activity signal").toBeLessThanOrEqual(0.5);
  await expect(search).toBeFocused();
  await expect(input).toHaveValue("");
});

test("drag, arrow keys and Home change only the mascot and preserve the draft", async ({ page }, info) => {
  await openHome(page);
  const input = editor(page, "en"), mascot = companion(page, "en"), stage = page.locator(".hc-greeting .hc-chibi-stage");
  const draft = "  Unsent fixture\nsecond line  ";
  await input.fill(draft);
  const start = await box(mascot), bounds = await box(stage);
  // A real captured pointer leaves BOTH the button and its allowed stage.
  await drag(page, mascot, bounds.width * 0.75, bounds.height);
  await expect.poll(async () => (await box(mascot)).x - start.x).toBeGreaterThan(5);
  await expect.poll(async () => (await box(mascot)).y - start.y).toBeGreaterThan(3);
  await expectInside(mascot, stage);
  await expect(input).toHaveValue(draft);
  await expect(page.getByRole("log")).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("dragged-1280-en.png"), animations: "disabled" });
  const after = await box(mascot);
  // Locator.press focuses the button first, just like a keyboard user tabbing to it.
  await mascot.press("ArrowLeft");
  await expect.poll(async () => (await box(mascot)).x).toBeLessThan(after.x - 1);
  await mascot.press("ArrowUp");
  await expect.poll(async () => (await box(mascot)).y).toBeLessThan(after.y - 1);
  await mascot.press("Home");
  await expectAt(mascot, start.x, start.y);
  await expect(mascot).toBeFocused();
  await mascot.press("ArrowDown");
  await expect.poll(async () => (await box(mascot)).y).toBeGreaterThan(start.y + 1);
  await mascot.click(); // a click resets; the click following a drag must not.
  await expectAt(mascot, start.x, start.y);
  await expect(input).toHaveValue(draft);
  await expect(page.getByRole("log")).toHaveCount(0);
});

test("reduced motion keeps gaze and artwork still while manual movement remains available", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await openHome(page);
  const input = editor(page, "en"), mascot = companion(page, "en"), start = await box(mascot);
  const chat = await box(page.locator(".hc-chat")), baseline = await eyePosition(mascot);
  await page.mouse.move(chat.x + chat.width - 8, chat.y + 10);
  await input.focus();
  const hop = await observeHop(mascot, () => page.keyboard.insertText("Reduced motion draft"));
  expect(hop.travel, "OS reduced motion suppresses the entire typing hop").toBeLessThanOrEqual(0.5);
  expect(await eyePosition(mascot), "OS reduced motion suppresses pointer following").toEqual(baseline);
  await expect(input).toBeFocused();
  await mascot.press("ArrowRight");
  await expect.poll(async () => (await box(mascot)).x).toBeGreaterThan(start.x + 1);
  await mascot.press("Home");
  await expectAt(mascot, start.x, start.y);
  await expect(input).toHaveValue("Reduced motion draft");
  await expect(page.getByRole("log")).toHaveCount(0);
});
