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

for (const theme of ["dark", "light"] as const) {
  test.describe(`mock-ups · ${theme}`, () => {
    // Shell states (Z4-DESKTOP-SHELL). Снимается при слиянии W2: the shell, composer, feed and dock are Z4's.
    for (const state of ["empty", "running", "ask", "approve", "access", "full"] as const) {
      test.fixme(`${state} (снимается при слиянии W2)`, async ({ page }, info) => {
        await setup(page, theme);
        await expect(page.locator(".step-card")).toHaveCount(0);
        await snap(page, info, `${state}-${theme}`);
      });
    }

    test("subagents: settings window mode with custom and built-in templates", async ({ page }, info) => {
      await setup(page, theme);
      const dialog = await openSettings(page, "Субагенты");
      await expect(dialog.getByRole("button", { name: /Назад к работе/ })).toBeVisible();
      await expect(dialog.getByRole("searchbox", { name: "Поиск в настройках" })).toBeVisible();
      for (const group of ["Основное", "Агент", "Данные"]) await expect(dialog.locator(".sx-nav-label", { hasText: group })).toBeVisible();
      await expect(dialog.getByRole("heading", { name: "Субагенты", level: 1 })).toBeVisible();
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
      const selected = dialog.getByRole("tab", { name: "Субагенты" });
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
      const dialog = await openSettings(page, "Субагенты");
      await dialog.getByRole("list", { name: "Свои субагенты" }).getByRole("button", { name: "Безопасность", exact: true }).click();
      await expect(dialog.getByRole("navigation", { name: "Навигация" })).toContainText("Субагенты");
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
      const settings = await openSettings(page, "Пресеты сессий");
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
    const dialog = await openSettings(page, "Субагенты");
    expect(await englishWords(dialog.locator(".sx-sett-side"))).toEqual([]);
    expect(await englishWords(dialog.locator(".sx-canvas"))).toEqual([]);
    await dialog.getByRole("list", { name: "Свои субагенты" }).getByRole("button", { name: "Безопасность", exact: true }).click();
    await expect(dialog.getByRole("textbox", { name: "Имя" })).toBeVisible();
    expect(await englishWords(dialog.locator(".sx-canvas"))).toEqual([]);
    await dialog.getByRole("tab", { name: "Пресеты сессий" }).click();
    expect(await englishWords(dialog.locator(".sx-canvas"))).toEqual([]);
    await dialog.getByRole("button", { name: "Сохранить текущую задачу" }).click();
    const preset = page.getByRole("dialog", { name: "Сохранить как пресет" });
    await expect(preset).toBeVisible();
    expect(await englishWords(preset)).toEqual([]);
  });
});
