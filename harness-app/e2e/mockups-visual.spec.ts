import { mkdirSync } from "node:fs";
import { expect, test, type Locator, type Page, type TestInfo } from "@playwright/test";

/*
 * W046-16: visual regression against the approved 0.1.4.6 mock-ups (`docs/sqwidix-v0.1.4.6/mockups`),
 * 9 states × 2 themes on the web preview (fake-core). The gate is computed styles and structure;
 * screenshots are attached for a human (pixel baselines differ between CI Ubuntu and SteamOS).
 * They are also written to `dist/mockups-visual/<state>-<theme>.png` for the side-by-side review.
 */

const THEMES = { dark: "zai-dark", light: "zai-light" } as const;
type Theme = keyof typeof THEMES;
type Rgba = [number, number, number, number];

test.use({ locale: "ru-RU" });

async function setup(page: Page, theme: Theme) {
  await page.addInitScript(([value]) => {
    try {
      localStorage.setItem("harness.studio.preferences.v1", JSON.stringify({ theme: value, fontSize: 14, codeFontSize: 13 }));
      localStorage.setItem("harness.studio.language.v1", "ru");
    } catch { /* storage is optional */ }
  }, [THEMES[theme]]);
  await page.goto("/");
  await expect(page.locator("#root")).not.toBeEmpty();
}

async function color(target: Locator, prop: "backgroundColor" | "color"): Promise<Rgba> {
  return target.evaluate((el, p) => {
    const ctx = document.createElement("canvas").getContext("2d", { willReadFrequently: true })!;
    const css = getComputedStyle(el)[p as "color"];
    ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = "#000"; ctx.fillStyle = css; ctx.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
    return [r!, g!, b!, a! / 255] as [number, number, number, number];
  }, prop);
}
const luminance = ([r, g, b]: Rgba) => {
  const lin = (v: number) => { const c = v / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
};
const contrast = (a: Rgba, b: Rgba) => { const [x, y] = [luminance(a), luminance(b)].sort((m, n) => n - m) as [number, number]; return (x + 0.05) / (y + 0.05); };

async function snap(page: Page, info: TestInfo, name: string) {
  const body = await page.screenshot({ animations: "disabled" });
  await info.attach(name, { body, contentType: "image/png" });
  mkdirSync("dist/mockups-visual", { recursive: true });
  await page.screenshot({ path: `dist/mockups-visual/${name}.png`, animations: "disabled" });
}

/** Canvas vs sidebar tone like the mock-ups: dark — canvas darker than the sidebar, light — the paper is lighter. */
async function expectCanvasTone(sidebar: Locator, canvas: Locator, theme: Theme) {
  const [side, can] = [await color(sidebar, "backgroundColor"), await color(canvas, "backgroundColor")];
  expect(side[3], "sidebar background").toBeGreaterThan(0);
  expect(can[3], "canvas background").toBeGreaterThan(0);
  if (theme === "dark") expect(luminance(can), "canvas is darker than the sidebar").toBeLessThan(luminance(side));
  else expect(luminance(can), "canvas is lighter than the sidebar").toBeGreaterThan(luminance(side));
}

/** Primary button is inverse: its fill is the text colour and its label is the canvas colour. */
async function expectInversePrimary(button: Locator, canvas: Locator, theme: Theme) {
  const [bg, fg, can] = [await color(button, "backgroundColor"), await color(button, "color"), await color(canvas, "backgroundColor")];
  expect(bg[3], "primary fill").toBe(1);
  if (theme === "dark") expect(luminance(bg), "light fill in the dark theme").toBeGreaterThan(0.7);
  else expect(luminance(bg), "dark fill in the light theme").toBeLessThan(0.05);
  expect(contrast(bg, fg), "label contrast").toBeGreaterThanOrEqual(7);
  expect(contrast(bg, can), "fill stands out of the canvas").toBeGreaterThanOrEqual(7);
}

async function openSettings(page: Page, tab: string) {
  await page.keyboard.press("Control+Comma");
  const dialog = page.getByRole("dialog", { name: "Настройки" });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("tab", { name: tab, exact: true }).click();
  return dialog;
}

/**
 * Launches a deterministic mock-up state on fake-core through the composer: the scenario travels in
 * `sessionStorage` exactly as it does in `cycle-*.spec.ts`, so nothing here depends on timing.
 */
async function launchMockup(page: Page, goal: string, scenario: Record<string, unknown>) {
  await page.evaluate(hooks => {
    window.sessionStorage.setItem("sqwidix:fake_scenario", JSON.stringify(hooks));
  }, scenario);
  await page.reload();
  const editor = page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
  await editor.fill(goal);
  await editor.press("Enter");
  await expect(page.locator(".hc-feed")).toBeVisible();
}

/** The destructive button is red in both themes and its label stands out of it (mock-up `full`, WCAG AA 4.5:1). */
async function expectDanger(button: Locator) {
  const [bg, fg] = [await color(button, "backgroundColor"), await color(button, "color")];
  expect(bg[3], "danger fill").toBe(1);
  expect(bg[0], "danger is red").toBeGreaterThan(bg[1] + 80);
  expect(bg[0]).toBeGreaterThan(bg[2] + 80);
  expect(contrast(bg, fg), "danger label contrast").toBeGreaterThanOrEqual(4.5);
}

const modeChip = (page: Page) => page.getByRole("button", { name: /^(Access mode|Режим доступа):/ });
const composerMenu = (page: Page) => page.getByRole("menu");
const pickMode = async (page: Page, label: string | RegExp) => {
  await modeChip(page).click();
  await composerMenu(page).getByRole("menuitemradio").filter({ hasText: label }).click();
};

for (const theme of ["dark", "light"] as const) {
  test.describe(`mock-ups · ${theme}`, () => {
    test("empty: faint squid watermark, one greeting, composer with project bar, 4 suggestions and preset cards", async ({ page }, info) => {
      await setup(page, theme);
      await expect(page.locator("html")).toHaveAttribute("data-theme", THEMES[theme]);
      // W046-12: no Harness wordmark, no instruction paragraphs and no «Fake core · Network» strip.
      await expect(page.locator(".hc-greeting .hc-wordmark")).toHaveCount(0);
      await expect(page.getByRole("button", { name: "Sqwidix companion", exact: true })).toHaveCount(0);
      await expect(page.getByText(/Fake core/i)).toHaveCount(0);
      const watermark = page.locator(".hc-empty .hc-watermark");
      const squid = watermark.locator(".sq-squid");
      await expect(squid).toBeVisible();
      // The squid is a watermark: ≤ 0.10 opacity, sized like the mock-up (≈ 120 px), centred above the greeting.
      expect.soft(parseFloat(await watermark.evaluate(el => getComputedStyle(el).opacity)), "watermark opacity").toBeLessThanOrEqual(0.1);
      const watermarkBox = await squid.boundingBox();
      expect.soft(Math.abs(watermarkBox!.width - 120), "watermark width ≈ 120").toBeLessThanOrEqual(24);
      await expect(page.locator(".hc-empty .hc-salutation")).toHaveCount(1);
      await expect(page.locator(".hc-salutation")).toHaveText(/С чего начнём/);
      // Composer radius 16, a round send button and four prompt chips under it.
      const composer = page.locator(".hc-composer");
      expect.soft(parseFloat(await composer.evaluate(el => getComputedStyle(el).borderTopLeftRadius)), "composer radius 16").toBeGreaterThanOrEqual(16);
      const send = page.locator(".hc-send");
      const sendBox = await send.boundingBox();
      expect.soft(sendBox!.width, "send is round").toBe(sendBox!.height);
      await expect(page.getByRole("group", { name: /^(Suggestions|Подсказки)$/ }).getByRole("button")).toHaveCount(4);
      // Preset cards of the empty screen (W046-04) and the sidebar tone of the mock-up.
      await expect(page.locator(".sx-preset-cards .sx-preset-card")).toHaveCount(2);
      await expectCanvasTone(page.locator(".st-sidebar"), page.locator(".st-canvas"), theme);
      await expect(page.locator(".step-card")).toHaveCount(0);
      await snap(page, info, `empty-${theme}`);
    });

    test("running: borderless feed, two live subagent rows, task and active pills", async ({ page }, info) => {
      await setup(page, theme);
      await launchMockup(page, "Пресеты сессий: модель хранения", { mockup: "running" });
      await expect(page.locator(".hc-feed .hc-user")).toContainText("Пресеты сессий: модель хранения");
      await expect(page.locator(".step-card")).toHaveCount(0);
      // Subagents are rows of the same feed: a role-coloured squid, name, goal and a spinner.
      const rows = page.locator(".hc-feed .hc-agent");
      await expect(rows).toHaveCount(2);
      await expect(rows.nth(0)).toContainText("Разведчик");
      await expect(rows.nth(1)).toContainText("Безопасность");
      await expect(rows.nth(0).locator(".sq-spin")).toHaveCount(1);
      await expect(rows.nth(0).locator("svg[data-color='teal']")).toHaveCount(1);
      await expect(rows.nth(1).locator("svg[data-color='violet']")).toHaveCount(1);
      // Service one-liners: icon + grey caption, never framed cards.
      const lines = page.locator(".hc-feed .hc-line");
      expect.soft(await lines.count(), "service one-liners").toBeGreaterThan(0);
      expect.soft(await lines.first().evaluate(el => getComputedStyle(el).borderTopWidth), "one-liners have no frame").toBe("0px");
      await expect(page.locator(".hc-feed .hc-working")).toBeVisible();
      // Pills above the composer: «Задачи N/M» and «Активно N».
      const pills = page.locator(".hc-pills");
      await expect(pills).toContainText("3/5");
      await expect(pills).toContainText(/Активно\s*2/);
      await expect(page.locator(".hc-send.hc-send-stop")).toHaveAttribute("aria-label", /^(Stop|Остановить)$/);
      await expectCanvasTone(page.locator(".st-sidebar"), page.locator(".st-canvas"), theme);
      await snap(page, info, `running-${theme}`);
      // W046-11: a subagent row opens its tab in the right pane.
      await rows.nth(0).click();
      const pane = page.locator(".si-pane");
      await expect(pane).toBeVisible();
      await expect(pane.locator("h2").first()).toHaveText("scout");
      await snap(page, info, `running-tab-${theme}`);
    });

    test("ask: two-question decision card in place of the composer, inverse primary", async ({ page }, info) => {
      await setup(page, theme);
      await launchMockup(page, "Пресеты сессий: модель хранения", { mockup: "ask" });
      const card = page.getByRole("region", { name: /^(Owner question|Вопрос владельцу)$/ });
      await expect(card).toBeVisible();
      await expect(page.locator(".hc-composer")).toHaveCount(0);
      // Tag, numbered options with explanations, the free-answer row and the ‹1/2› pager.
      await expect(card.locator(".sq-tag")).toHaveText("Файлы");
      await expect(card.getByRole("radio")).toHaveCount(4);
      await expect(card.locator(".hc-decide-pg")).toContainText("1/2");
      await expect(card.getByRole("textbox")).toBeVisible();
      // The card separates by tone: the options have no frame, the primary button is inverse.
      expect.soft(await card.locator(".hc-opt").first().evaluate(el => getComputedStyle(el).borderTopWidth), "options have no frame").toBe("0px");
      const primary = card.locator(".hc-decide-actions .sq-btn-p");
      await expect(primary).toBeEnabled();
      await expectInversePrimary(primary, page.locator(".st-canvas"), theme);
      await snap(page, info, `ask-${theme}`);
      // The pager moves to the second question; the tag follows it.
      await card.getByRole("button", { name: /Следующий вопрос/ }).click();
      await expect(card.locator(".hc-decide-pg")).toContainText("2/2");
      await expect(card.locator(".sq-tag")).toHaveText("Хранение");
    });

    test("approve: write permission with its patch in place of the composer", async ({ page }, info) => {
      await setup(page, theme);
      await launchMockup(page, "Пресеты сессий: модель хранения", { mockup: "approve" });
      const card = page.getByRole("region", { name: /^(Permission request|Запрос разрешения)$/ });
      await expect(card).toBeVisible();
      await expect(page.locator(".hc-composer")).toHaveCount(0);
      await expect(card.locator(".sq-tag")).toHaveText("Разрешение");
      await expect(card.locator(".hc-decide-stat")).toHaveText("+48 −0");
      // The patch of the requested file is attached to the card (mock-up `approve`, W046-11).
      const diff = card.locator(".hc-diff");
      await expect(diff).toBeVisible();
      await expect(diff.locator(".hc-diff-head")).toContainText("harness/src/harness/presets.py");
      await expect(diff.locator(".hc-diff-line.add")).toHaveCount(15);
      const added = await color(diff.locator(".hc-diff-line.add").first(), "backgroundColor");
      expect(added[3], "added line is tinted").toBeGreaterThan(0);
      // Medium risk: Allow once, the two persistent scopes, Deny and the free row — five options (mock-up `approve`).
      await expect(card.locator(".hc-opt")).toHaveCount(5);
      await expect(card.getByRole("radio", { name: /^1\. / })).toHaveAttribute("aria-checked", "true");
      const secondary = card.locator(".hc-decide-actions .sq-btn-s");
      expect.soft(parseFloat(await secondary.evaluate(el => getComputedStyle(el).borderTopWidth)) || 0, "Deny is an outline button").toBeGreaterThan(0);
      await expectInversePrimary(card.locator(".hc-decide-actions .sq-btn-p"), page.locator(".st-canvas"), theme);
      await snap(page, info, `approve-${theme}`);
    });

    test("access: mode menu with four modes, deadline menu with time and steps only", async ({ page }, info) => {
      await setup(page, theme);
      await modeChip(page).click();
      const modes = composerMenu(page).getByRole("menuitemradio");
      await expect(modes).toHaveCount(4);
      for (const label of ["Только план", "Спрашивать перед правками", "Спрашивать при риске", "Полный доступ"]) await expect(modes.filter({ hasText: label })).toBeVisible();
      await snap(page, info, `access-${theme}`);
      await composerMenu(page).focus();
      await page.keyboard.press("Escape");
      await expect(composerMenu(page)).toHaveCount(0);
      const deadline = page.getByRole("button", { name: /^(Deadline|Срок):/ });
      await deadline.click();
      for (const label of [/без лимита/i, /30 минут/i, /2 часа/i, /200 шагов/i, /свой/i]) await expect(composerMenu(page).getByText(label)).toBeVisible();
      await expect(composerMenu(page)).not.toContainText(/токен/i);
      await snap(page, info, `access-deadline-${theme}`);
    });

    test("full: the full-access modal waits for the acknowledgement and never offers «never»", async ({ page }, info) => {
      await setup(page, theme);
      await pickMode(page, "Полный доступ");
      const dialog = page.getByRole("dialog");
      await expect(dialog).toBeVisible();
      await expect(dialog).toContainText("Включить полный доступ?");
      await expect(dialog.locator("li")).toHaveCount(3);
      await expect(dialog.getByRole("note")).toContainText("жёсткий пол");
      const confirm = dialog.locator(".sq-btn-d");
      await expect(confirm).toBeDisabled();
      await expect(dialog).not.toContainText(/\bникогда\b/i);
      await expectDanger(confirm);
      await snap(page, info, `full-${theme}`);
      await dialog.getByRole("checkbox").check();
      await expect(confirm).toBeEnabled();
    });

    test("subagents: settings window mode with custom and built-in templates", async ({ page }, info) => {
      await setup(page, theme);
      const dialog = await openSettings(page, "Субагенты и права");
      await expect(dialog.getByRole("button", { name: /Назад к работе/ })).toBeVisible();
      await expect(dialog.getByRole("searchbox", { name: "Поиск в настройках" })).toBeVisible();
      for (const group of ["Основное", "Агент", "Данные"]) await expect(dialog.locator(".sx-nav-label", { hasText: group })).toBeVisible();
      await expect(dialog.getByRole("heading", { name: "Субагенты и права", level: 1 })).toBeVisible();
      await expect(dialog.getByText("Этот компьютер · Пользователь")).toBeVisible();
      const own = dialog.getByRole("list", { name: "Свои субагенты" }).getByRole("listitem");
      await expect(own).toHaveCount(3);
      await expect(dialog.getByText("Свои · 3")).toBeVisible();
      await expect(dialog.getByRole("list", { name: "Встроенные субагенты" }).getByRole("listitem")).toHaveCount(1);
      await expect(own.nth(0)).toContainText("как у задачи");
      await expect(own.nth(0)).toContainText("только чтение · 4");
      await expect(own.nth(1)).toContainText("qwen3-coder");
      await expect(own.nth(1)).toContainText("5 инструментов");
      await expect(dialog.getByRole("switch", { name: "Включён: Тестировщик" })).toHaveAttribute("aria-checked", "false");
      await expect(dialog.getByRole("switch", { name: "Включён: Разведчик" })).toHaveAttribute("aria-checked", "true");
      // Avatar colour comes from the template.
      await expect(own.nth(0).locator("svg[data-color='teal']")).toHaveCount(1);
      await expect(own.nth(1).locator("svg[data-color='violet']")).toHaveCount(1);
      const canvas = dialog.locator(".sx-canvas");
      await expectCanvasTone(dialog, canvas, theme);
      await expectInversePrimary(dialog.getByRole("button", { name: "Новый" }), canvas, theme);
      // Selected nav row is a tone, not a frame.
      const selected = dialog.getByRole("tab", { name: "Субагенты и права" });
      expect((await color(selected, "backgroundColor"))[3]).toBeGreaterThan(0);
      expect(await selected.evaluate((el) => parseFloat(getComputedStyle(el).borderTopWidth) || 0)).toBe(0);
      await expect(page.locator(".step-card")).toHaveCount(0);
      await snap(page, info, `subagents-${theme}`);
      // Search filters the list (after the canonical snapshot).
      await dialog.getByRole("searchbox", { name: "Поиск субагентов" }).fill("тест");
      await expect(own).toHaveCount(1);
    });

    test("editor: template fields, eight colours, risky tools marked red", async ({ page }, info) => {
      await setup(page, theme);
      const dialog = await openSettings(page, "Субагенты и права");
      await dialog.getByRole("list", { name: "Свои субагенты" }).getByRole("button", { name: "Безопасность", exact: true }).click();
      await expect(dialog.getByRole("navigation", { name: "Навигация" })).toContainText("Субагенты и права");
      await expect(dialog.getByRole("textbox", { name: "Имя" })).toHaveValue("Безопасность");
      await expect(dialog.getByRole("radiogroup", { name: "Цвет" }).getByRole("radio")).toHaveCount(8);
      await expect(dialog.getByRole("radio", { name: "Фиолетовый" })).toHaveAttribute("aria-checked", "true");
      await expect(dialog.getByRole("combobox", { name: "Модель" })).toHaveValue("qwen3-coder");
      await expect(dialog.getByRole("textbox", { name: "Описание" })).toHaveValue(/секреты/);
      const grid = dialog.getByRole("group", { name: "Разрешённые инструменты" });
      await expect(grid.getByRole("checkbox", { name: "Чтение" })).toBeChecked();
      await expect(grid.getByRole("checkbox", { name: "Запись" })).not.toBeChecked();
      for (const risky of ["Запись", "Команды", "Сеть"]) {
        const dot = grid.locator("label", { hasText: risky }).locator(".sx-risk-dot");
        await expect(dot).toHaveCount(1);
        const [r, g, b] = await color(dot, "backgroundColor");
        expect(r, `${risky}: red dot`).toBeGreaterThan(g + 60);
        expect(r).toBeGreaterThan(b + 60);
      }
      await expect(grid.locator("label", { hasText: "Чтение" }).locator(".sx-risk-dot")).toHaveCount(0);
      await expect(dialog.getByRole("textbox", { name: "Системный промпт" })).toHaveValue(/дифф/);
      await expect(dialog.getByRole("switch", { name: "Подмешивать AGENTS.md" })).toHaveAttribute("aria-checked", "true");
      await expect(dialog.getByRole("button", { name: "Удалить" })).toBeVisible();
      await expect(dialog.getByRole("button", { name: "Отмена" })).toBeVisible();
      const canvas = dialog.locator(".sx-canvas");
      await expectCanvasTone(dialog, canvas, theme);
      await expectInversePrimary(dialog.getByRole("button", { name: "Сохранить" }), canvas, theme);
      await snap(page, info, `editor-${theme}`);
    });

    test("preset: save dialog with layers, files off by default, keys note", async ({ page }, info) => {
      await setup(page, theme);
      const settings = await openSettings(page, "Пресеты");
      await expect(settings.getByRole("list", { name: "Пресеты сессий" }).getByRole("listitem")).toHaveCount(2);
      await settings.getByRole("button", { name: "Сохранить текущую задачу" }).click();
      const dialog = page.getByRole("dialog", { name: "Сохранить как пресет" });
      await expect(dialog).toBeVisible();
      await expect(dialog.getByRole("textbox", { name: "Название" })).toBeVisible();
      await expect(dialog.getByRole("combobox", { name: "До какого хода" })).toBeVisible();
      const layers = dialog.getByRole("group", { name: "Что сохранить" });
      for (const [name, on] of [["Разговор", true], ["Инструкции", true], ["Настройки", true], ["Файлы", false], ["Вид", true]] as const) {
        await expect(layers.getByRole("switch", { name })).toHaveAttribute("aria-checked", String(on));
      }
      await expect(layers.getByRole("combobox", { name: "Режим разговора" })).toHaveValue("full");
      await expect(dialog.getByRole("note")).toContainText("Ключи и токены не сохраняются");
      await expect(dialog.getByRole("note")).toContainText("env:NAME");
      const save = dialog.getByRole("button", { name: "Сохранить пресет" });
      await expect(save).toBeDisabled();
      await dialog.getByRole("textbox", { name: "Название" }).fill("Пресеты · разведка готова");
      await expect(save).toBeEnabled();
      const card = await color(dialog, "backgroundColor");
      expect(card[3]).toBe(1);
      await expectInversePrimary(save, dialog, theme);
      await snap(page, info, `preset-${theme}`);
      await save.click();
      await expect(dialog).toBeHidden();
      await expect(settings.getByRole("list", { name: "Пресеты сессий" }).getByRole("listitem")).toHaveCount(3);
    });
    test("narrow: 360px and 768px empty screen have no horizontal overflow", async ({ page }, info) => {
      await setup(page, theme);
      for (const width of [768, 360] as const) {
        await page.setViewportSize({ width, height: 740 });
        await expect(page.locator(".hc-composer")).toBeVisible();
        const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
        expect.soft(overflow, `no horizontal overflow at ${width}px`).toBeLessThanOrEqual(1);
        await snap(page, info, `narrow-${width}-${theme}`);
      }
    });
  });
}

/** W046-17: no English copy on the Z5 screens in Russian (identifiers, paths and model ids are verbatim). */
test.describe("ru copy on settings, editor and preset dialog", () => {
  const ALLOWED = /^(?:MCP|Esc|qwen3-coder|general|slash|Sqwidix|SSH|LLM|URL|ID|API|JSON|Base|read-only|CLI|CI)$/;
  /** Identifiers that contain punctuation: cut out whole, they are never UI copy (file names, paths, ids). */
  const VERBATIM = [
    "AGENTS.md", "SKILL.md", "MCP-серверы", "env:NAME", "sha256", "~/.sqwidix/presets", "untrusted_content", "facts.json",
    ".harness/commands/*.md", "http://", "https://", "0600", "Ctrl+N", "Ctrl+K", "Ctrl+,", "Ctrl+B", "Ctrl+J", "Ctrl+Shift+M",
  ];
  async function englishWords(scope: Locator): Promise<string[]> {
    const text = await scope.evaluate((root) => {
      const out: string[] = [];
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      for (let n = walker.nextNode(); n; n = walker.nextNode()) {
        const el = n.parentElement;
        if (!el || el.closest("[hidden], option, input, textarea, kbd, .sx-mono, code, pre")) continue;
        if (getComputedStyle(el).display === "none" || getComputedStyle(el).visibility === "hidden") continue;
        out.push(n.textContent ?? "");
      }
      for (const el of root.querySelectorAll<HTMLElement>("[aria-label], [title], [placeholder]")) {
        for (const a of ["aria-label", "title", "placeholder"]) { const v = el.getAttribute(a); if (v) out.push(v); }
      }
      return out.join(" ");
    });
    // Verbatim identifiers (file names, model ids, abbreviations) are removed whole before splitting on
    // punctuation, otherwise `AGENTS.md` would be read as the two words "AGENTS" and "md".
    const verbatim = VERBATIM.reduce((acc, token) => acc.split(token).join(" "), text);
    return [...new Set(verbatim.split(/[\s«»"(),.:;!?·—–]+/).filter((w) => /[A-Za-z]{2,}/.test(w) && !ALLOWED.test(w)))];
  }

  test("subagents, editor and preset dialog have no English words", async ({ page }) => {
    await setup(page, "dark");
    const dialog = await openSettings(page, "Субагенты и права");
    expect(await englishWords(dialog.locator(".sx-sett-side"))).toEqual([]);
    expect(await englishWords(dialog.locator(".sx-canvas"))).toEqual([]);
    await dialog.getByRole("list", { name: "Свои субагенты" }).getByRole("button", { name: "Безопасность", exact: true }).click();
    await expect(dialog.getByRole("textbox", { name: "Имя" })).toBeVisible();
    expect(await englishWords(dialog.locator(".sx-canvas"))).toEqual([]);
    await dialog.getByRole("tab", { name: "Пресеты" }).click();
    expect(await englishWords(dialog.locator(".sx-canvas"))).toEqual([]);
    await dialog.getByRole("button", { name: "Сохранить текущую задачу" }).click();
    const preset = page.getByRole("dialog", { name: "Сохранить как пресет" });
    await expect(preset).toBeVisible();
    expect(await englishWords(preset)).toEqual([]);
  });
});
