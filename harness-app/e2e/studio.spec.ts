import { expect, test as base, type Locator, type Page, type TestInfo } from "@playwright/test";
import { openDiff } from "./composer-launch";
import { saveNote } from "./composer-note";

// Keep Playwright's per-test page/context. Install guards before the first
// navigation (including in the lazy-chunk test), not after the app has loaded.
const test = base.extend({
  page: async ({ page, context, baseURL }, use) => {
    const origin = new URL(baseURL!).origin;
    const problems: string[] = [];
    page.on("pageerror", error => problems.push(`pageerror: ${error.message}`));
    page.on("console", msg => { if (msg.type() === "error") problems.push(`console.error: ${msg.text()}`); });
    await context.route("**/*", async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (request.method() === "GET" && url.origin === origin && (url.pathname === "/" || url.pathname.startsWith("/assets/"))) {
        await route.continue();
      } else {
        problems.push(`Unexpected ${request.resourceType()} request: ${request.method()} ${url.origin}${url.pathname}`);
        await route.abort("blockedbyclient");
      }
    });
    await context.routeWebSocket("**/*", socket => {
      problems.push("Unexpected WebSocket connection");
      socket.close(); // No connectToServer(): the attempted connection never leaves the context.
    });
    await use(page);
    expect(problems, "Offline renderer must not contact services or emit browser errors").toEqual([]);
  },
});

const ui = {
  en: { settings: "Settings", dialog: "Settings", tab: "General & appearance", language: "Interface language", close: /Back to work/, message: "Message", staging: "Staging ID" },
  ru: { settings: "Настройки", dialog: "Настройки", tab: "Общее и вид", language: "Язык интерфейса", close: /Назад к работе/, message: "Сообщение", staging: "ID снимка staging" },
} as const;
type Lang = keyof typeof ui;
const button = (scope: Page | Locator, name: string | RegExp) => scope.getByRole("button", { name, exact: typeof name === "string" });
const message = (page: Page, lang: Lang) => page.getByRole("textbox", { name: ui[lang].message, exact: true });
const dialog = (page: Page, lang: Lang) => page.getByRole("dialog", { name: ui[lang].dialog, exact: true });
const languageSelect = (page: Page, lang: Lang) => dialog(page, lang).getByRole("combobox", { name: ui[lang].language, exact: true });

async function openAppearance(page: Page, lang: Lang) {
  await button(page, ui[lang].settings).click();
  const appearance = dialog(page, lang).getByRole("tab", { name: ui[lang].tab, exact: true });
  await appearance.click();
  await expect(appearance).toHaveAttribute("aria-selected", "true");
  await expect(languageSelect(page, lang)).toHaveValue(lang);
}
async function selectLanguage(page: Page, from: Lang, to: Lang) {
  await languageSelect(page, from).selectOption(to);
  await expect(page.locator("html")).toHaveAttribute("lang", to);
  await expect(languageSelect(page, to)).toHaveValue(to);
  await expect(dialog(page, to).getByRole("tabpanel", { name: ui[to].tab, exact: true })).toBeVisible();
}
async function evidence(page: Page, info: TestInfo, name: string) {
  await page.screenshot({ path: info.outputPath(`${name}.png`), animations: "disabled" });
}

// Check before any action can auto-scroll a clipped control into view. Scrollable
// long transcripts/settings content are intentional, scrolling the outer page is not.
async function fitsScreen(page: Page, controls: Locator) {
  const root = page.locator("html");
  expect(await root.evaluate(el => ({ x: el.scrollWidth - el.clientWidth, y: el.scrollHeight - el.clientHeight })), "document overflow").toEqual({ x: 0, y: 0 });
  const items = await controls.all();
  expect(items.length, "there must be controls to measure").toBeGreaterThan(0);
  for (const el of items) await expect(el).toBeInViewport({ ratio: 0.99 });
  const covered = await controls.evaluateAll(elements => elements.filter(el => {
    const { x, y, width, height } = el.getBoundingClientRect();
    return !el.contains(document.elementFromPoint(x + width / 2, y + height / 2));
  }).map(el => el.getAttribute("aria-label") || el.textContent?.trim() || el.tagName));
  expect(covered, "control centers must be reachable on screen").toEqual([]);
}

test("English browser locale starts in English (fixed e2e locale en-US)", async ({ page }) => {
  await page.goto("/");
  expect(await page.evaluate(() => navigator.language)).toBe("en-US");
  await expect(page.locator("html")).toHaveAttribute("lang", "en");
  await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeVisible();
});

test.describe("Russian system locale", () => {
  test.use({ locale: "ru-RU" });
  test("starts in Russian until a language is chosen", async ({ page }) => {
    await page.goto("/");
    expect(await page.evaluate(() => navigator.language)).toBe("ru-RU");
    await expect(page.locator("html")).toHaveAttribute("lang", "ru");
    await expect(page.getByRole("heading", { name: "Проекты", exact: true })).toBeVisible();
    await expect(button(page, "Отправить")).toBeVisible();
    await expect(page.locator(".hc-greeting")).toContainText("С чего начнём?");
    await expect(page.locator(".hc-greeting")).not.toContainText(/Доброе утро|Добрый день|Добрый вечер|Доброй ночи/);
  });
});

test("an explicit language choice persists and switches back", async ({ page }, info) => {
  await page.goto("/");
  await expect(page.locator("html")).toHaveAttribute("lang", "en");
  await expect(page.getByRole("heading", { name: "Projects", exact: true })).toBeVisible();
  await expect(button(page, "Send")).toBeVisible();
  await evidence(page, info, "home-en");
  await openAppearance(page, "en");
  await expect(languageSelect(page, "en").getByRole("option")).toHaveText(["English", "Русский"]);
  await evidence(page, info, "appearance-en");
  await selectLanguage(page, "en", "ru");
  await evidence(page, info, "appearance-ru");
  await button(dialog(page, "ru"), ui.ru.close).click();
  await expect(page.getByRole("heading", { name: "Проекты", exact: true })).toBeVisible();
  await expect(button(page, "Отправить")).toBeVisible();
  await evidence(page, info, "home-ru");

  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("lang", "ru");
  await expect(message(page, "ru")).toBeVisible();
  await openAppearance(page, "ru");
  await selectLanguage(page, "ru", "en");
  await button(dialog(page, "en"), ui.en.close).click();
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("lang", "en");
  await expect(button(page, "Settings")).toBeVisible();
  await expect(button(page, "Send")).toBeVisible();
});

test("live language changes preserve authored text, drafts and inspector input", async ({ page }) => {
  await page.goto("/");
  const authored = "Новый тред / New thread — user text";
  const draft = "  Оформление / Appearance\nоставить как есть  ";
  const staging = "Draft-007";
  await saveNote(page, authored);
  await expect(page.getByRole("log")).toContainText("No agent was started.");
  await message(page, "en").fill(draft);
  await openDiff(page, "en");
  await page.getByRole("textbox", { name: ui.en.staging }).fill(staging); // Only type; never request staging.
  for (const [from, to] of [["en", "ru"], ["ru", "en"]] as const) {
    await openAppearance(page, from);
    await selectLanguage(page, from, to);
    await button(dialog(page, to), ui[to].close).click();
    await expect(message(page, to)).toHaveValue(draft);
    await expect(page.getByRole("textbox", { name: ui[to].staging })).toHaveValue(staging);
    await expect(page.getByRole("heading", { name: authored, level: 1, exact: true })).toBeVisible();
    await expect(page.getByRole("log")).toContainText(authored);
    await expect(page.getByRole("log")).toContainText(to === "ru" ? "Агент не запускался." : "No agent was started.");
  }
});

test("Ctrl+K adds and finds the in-memory example project", async ({ page }, info) => {
  await page.goto("/");
  const projects = page.getByRole("region", { name: "Projects", exact: true });
  await expect(button(projects, "Example project")).toHaveCount(0);
  await page.keyboard.press("Control+k");
  const palette = page.getByRole("dialog", { name: "Command Palette" });
  const search = palette.getByRole("combobox", { name: "Search commands, projects and threads" });
  await expect(search).toBeFocused();
  await search.fill("project");
  await palette.getByRole("option", { name: "Choose folder Project", exact: true }).click();
  await expect(button(projects, "Example project")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("status")).toContainText("No files on this device were opened");
  await page.keyboard.press("Control+k");
  await search.fill("Example project");
  const result = palette.getByRole("listbox").getByRole("option", { name: "Example project Folder", exact: true });
  await expect(result).toHaveAttribute("aria-selected", "true");
  await evidence(page, info, "palette-project");
  await search.press("Enter");
  await expect(palette).toBeHidden();
  await expect(button(projects, "Example project")).toHaveAttribute("aria-pressed", "true");
});

// Measure the real srcdoc's paint, not the iframe element's CSS. A transparent
// root AND body let Chromium paint its own (potentially white) frame canvas.
async function expectReadableCard(card: Locator, body: Locator) {
  const token = await card.evaluate(el => getComputedStyle(el).getPropertyValue("--bg-card").trim());
  await expect(async () => {
    const paint = await body.evaluate((body, surface) => {
      const style = getComputedStyle(body);
      const ctx = new OffscreenCanvas(1, 1).getContext("2d", { willReadFrequently: true })!;
      // Resolve CSS colors to sRGB bytes; source-over composites the body onto html.
      // Only the detached 1px canvas is drawn on; the application is untouched.
      const pixel = (...colors: string[]) => {
        ctx.clearRect(0, 0, 1, 1);
        for (const color of colors) {
          if (!CSS.supports("color", color)) throw new Error(`Unresolved CSS color: ${color}`);
          ctx.fillStyle = color;
          ctx.fillRect(0, 0, 1, 1);
        }
        const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
        return [r!, g!, b!, a!] as const;
      };
      return { ink: pixel(style.color), background: pixel(getComputedStyle(body.ownerDocument.documentElement).backgroundColor, style.backgroundColor), expected: pixel(surface) };
    }, token);
    expect(paint.background[3], "sandboxed document must paint an opaque surface").toBe(255);
    expect(paint.background, "frame background must match the parent card's --bg-card").toEqual(paint.expected);
    expect(paint.ink[3], "body text must be opaque").toBe(255);
    const linear = (n: number) => (n / 255 <= 0.04045 ? n / 255 / 12.92 : ((n / 255 + 0.055) / 1.055) ** 2.4);
    const luminance = ([r, g, b]: typeof paint.ink) => 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
    const a = luminance(paint.ink), b = luminance(paint.background);
    expect((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05), "WCAG normal-text contrast").toBeGreaterThanOrEqual(4.5);
  }).toPass({ timeout: 3_000 }); // theme changes replace srcdoc asynchronously
  return token;
}

test("example loads formatted Markdown lazily and displays its passive sandboxed card under CSP", async ({ page }, info) => {
  const markdown: number[] = [];
  page.on("response", response => {
    if (/^\/assets\/MarkdownView-[^/]+\.js$/.test(new URL(response.url()).pathname)) markdown.push(response.status());
  });
  await page.goto("/");
  const csp = 'meta[http-equiv="Content-Security-Policy" i]';
  await expect(page.locator(csp)).toHaveAttribute("content", /(?:^|;)\s*script-src 'self'\s*(?:;|$)/);
  await expect(message(page, "en")).toBeVisible();
  expect(markdown, "no Markdown chunk on the empty home screen").toEqual([]);
  await page.getByLabel("Local actions", { exact: true }).click(); // native <summary>
  await button(page, "Open example thread").click();
  await expect(page.getByRole("heading", { name: "Welcome screen review", level: 1 })).toBeVisible();
  const history = page.getByRole("log");
  await expect(history.getByRole("strong").filter({ hasText: "Open a local diff and leave a comment on a line." })).toBeVisible();
  expect(markdown, "the production lazy chunk was fetched successfully").toEqual([200]);
  const card = history.getByRole("article", { name: "Card: Review summary" });
  const frame = card.getByTitle("Review summary", { exact: true });
  await expect(frame).toHaveAttribute("sandbox", "");
  await expect(frame).toHaveAttribute("referrerpolicy", "no-referrer");
  const inside = frame.contentFrame();
  await expect(inside.getByText("The suggested wording is ready for review.", { exact: false })).toBeVisible();
  const policy = inside.locator(csp);
  await expect(policy).toHaveAttribute("content", /(?:^|;)\s*default-src 'none'\s*(?:;|$)/);
  await expect(policy).toHaveAttribute("content", /(?:^|;)\s*form-action 'none'\s*(?:;|$)/);
  await expect(policy).not.toHaveAttribute("content", /(?:^|;)\s*script-src\s+(?!'none'\s*(?:;|$))/);
  await expect(inside.locator("script, form, iframe, [src]")).toHaveCount(0);
  await evidence(page, info, "example-card-and-diff");
  const body = inside.locator("body");
  const dark = await expectReadableCard(card, body);
  await openAppearance(page, "en");
  const light = dialog(page, "en").getByRole("radio", { name: "Light", exact: true });
  // The preview swatch covers the native input; click its visible HTML label.
  await dialog(page, "en").locator("label").filter({ has: page.getByRole("radio", { name: "Light", exact: true }) }).click();
  await expect(light).toBeChecked();
  await button(dialog(page, "en"), ui.en.close).click();
  expect(await expectReadableCard(card, body), "changing the theme must repaint the same card").not.toBe(dark);
  await evidence(page, info, "example-card-light");
  await button(card, "Add a note").click();
  await expect(history).toContainText("Check contrast in the light theme.");
  await expect(history).toContainText("No agent was started.");
});

test("Diff opens a real file chooser, keeps imported patch read-only and posts a line comment", async ({ page }, info) => {
  await page.goto("/");
  const draft = "Unsent composer draft";
  await message(page, "en").fill(draft);
  await openDiff(page, "en");
  const diff = page.getByRole("tabpanel", { name: "Diff", exact: true });
  const chooserEvent = page.waitForEvent("filechooser");
  await button(diff, "Open patch").click();
  const chooser = await chooserEvent;
  expect(await chooser.element().getAttribute("accept")).toBe(".patch,.diff");
  const path = "notes/e2e.txt";
  await chooser.setFiles({ name: "review.patch", mimeType: "text/plain", buffer: Buffer.from(`--- a/${path}\n+++ b/${path}\n@@ -4 +4 @@\n-Before\n+After\n`) });
  await expect(diff.getByText("Local patch · read-only", { exact: true })).toBeVisible();
  await expect(diff.getByRole("checkbox", { name: `Select ${path}` })).toBeDisabled();
  await expect(button(diff, "Apply selected · 0")).toBeDisabled();
  await expect(button(diff, "Rollback")).toHaveCount(0);
  await button(diff, "Split").click();
  await button(diff, `${path}:4 · after · After`).click();
  const add = button(diff, "Add comment");
  await expect(add).toBeDisabled();
  const note = "  Keep this line / Не менять.  ";
  await diff.getByRole("textbox", { name: `Comment on ${path}:4` }).fill(note);
  await evidence(page, info, "diff-line-comment");
  await openAppearance(page, "en");
  await selectLanguage(page, "en", "ru");
  await button(dialog(page, "ru"), ui.ru.close).click();
  const translated = page.getByRole("tabpanel");
  await expect(translated.getByRole("textbox", { name: `Комментарий к ${path}:4` })).toHaveValue(note);
  await expect(button(translated, "Рядом")).toHaveAttribute("aria-pressed", "true");
  await expect(translated.getByRole("checkbox", { name: `Выбрать ${path}` })).toBeDisabled();
  await evidence(page, info, "diff-line-comment-ru");
  await button(translated, "Добавить комментарий").click();
  await expect(page.getByRole("log")).toContainText(`${path}:4 — ${note.trim()}`);
  await expect(message(page, "ru")).toHaveValue(draft);
  await expect(button(translated, "Применить выбранное · 0")).toBeDisabled();
});

for (const width of [1280, 390]) {
  test(`home and inspector controls fit the ${width}×800 viewport`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 800 });
    await page.goto("/");
    for (const lang of ["en", "ru"] as const) {
      if (lang === "ru") {
        await openAppearance(page, "en");
        await selectLanguage(page, "en", "ru");
        await languageSelect(page, "ru").scrollIntoViewIfNeeded();
        await fitsScreen(page, languageSelect(page, "ru").or(button(dialog(page, "ru"), ui.ru.close)));
        await button(dialog(page, "ru"), ui.ru.close).click();
      }
      await expect(message(page, lang)).toBeVisible();
      await fitsScreen(page, page.getByRole("button").or(page.getByRole("combobox")).or(message(page, lang)));
      await evidence(page, info, `home-${lang}-${width}`);
    }
    await openDiff(page, "ru");
    const panel = page.getByRole("tabpanel", { name: "Изменения", exact: true });
    await expect(panel).toBeVisible();
    await expect(panel.getByRole("region", { name: "Изменения и синхронизация", exact: true })).toBeVisible();
    await fitsScreen(page, panel.getByRole("button").or(panel.getByRole("textbox")));
    await evidence(page, info, `inspector-ru-${width}`);
    if (width < 900) {
      await expect(page.getByRole("dialog", { name: "Инспектор", exact: true })).toBeVisible();
      await button(page, "Скрыть инспектор").click();
      await button(page, "Открыть навигацию").click();
      const nav = page.getByRole("dialog", { name: "Навигация", exact: true });
      await fitsScreen(page, nav.getByRole("button"));
      await evidence(page, info, `navigation-ru-${width}`);
    }
  });
}
