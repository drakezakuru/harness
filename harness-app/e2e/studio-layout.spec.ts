import { expect, test, type Locator, type Page } from "@playwright/test";
import { openDiff } from "./composer-launch";
import { saveNote } from "./composer-note";

const sizes = [[320, 568], [360, 640], [800, 600], [1280, 800]] as const;
const names = ["A", "B"].map(end => `Layout-${"Ж".repeat(54)}-${end}`);
const threadTitle = `Layout-thread-${"Ш".repeat(66)}`;
const copy = {
  en: { nav: "Open navigation", settings: "Settings", close: /Back to work/, palette: "Command Palette", folders: "General & appearance", diffView: "Diff & Sync", active: /^Active\b/, filter: "Message filter", thought: "Thought", hide: "Hide inspector", message: "Message" },
  ru: { nav: "Открыть навигацию", settings: "Настройки", close: /Назад к работе/, palette: "Палитра команд", folders: "Общее и вид", diffView: "Изменения и синхронизация", active: /^Активно /, filter: "Фильтр сообщений", thought: "Размышления", hide: "Скрыть инспектор", message: "Сообщение" },
} as const;
type Lang = keyof typeof copy;

// No persistent profile, real folder picker or native connection. Stub only
// boot metadata and read-only inventories rendered by the Settings tabs.
async function openStudio(page: Page, lang: Lang, width: number, height: number) {
  await page.setViewportSize({ width, height });
  await page.addInitScript(({ lang, names }) => {
    localStorage.setItem("harness.studio.language.v1", lang);
    localStorage.setItem("harness.studio.preferences.v1", JSON.stringify({ fontSize: 18, codeFontSize: 18 }));
    window.harnessDesktop = {
      async rpc(request) {
        if (request.type === "folder.list") return { ok: true, data: names.map((name, i) => ({ id: `fixture-${i}`, name })) };
        if (request.type === "app.info") return { ok: true, data: { version: "0.0.0", platform: "linux", profile: "missing", cli: "", operations: [] } };
        if (request.type === "invoke") {
          const { op, params, folderId } = request;
          const sections = ["skills", "hooks", "mcp", "subagents", "data-memory"];
          const fixtureFolder = names.some((_, i) => folderId === `fixture-${i}`);
          const section = params?.settingsSection;
          const frame = op === "model.get" && folderId === undefined && Object.keys(params ?? {}).length === 0
            ? { type: op, baseUrl: "", model: "", hasKeyFile: false, keyFileName: null }
            : op === "presets.list" && folderId === undefined && Object.keys(params ?? {}).length === 0
            ? { type: op, presets: [] }
            : op === "subagents.list" && folderId === undefined && Object.keys(params ?? {}).length === 0
            ? { type: op, subagents: [] }
            : op === "commands.list" && fixtureFolder && Object.keys(params ?? {}).length === 0
            ? { type: op, commands: [] }
            : op === "workspace.settings" && fixtureFolder && typeof section === "string" && sections.includes(section) && Object.keys(params ?? {}).length === 1
            ? { type: op, section, items: [] }
            : null;
          if (frame) return { ok: true, data: { ok: true, op, exitCode: 0, frames: [frame], text: "" } };
        }
        const operation = request.type === "invoke" ? ` ${request.op}` : "";
        console.error(`Unexpected fixture RPC: ${request.type}${operation}`);
        throw new Error("Unexpected operation in layout tests");
      },
      onEvent: () => () => {},
    };
  }, { lang, names });
  await page.goto("/");
  await expect(page.locator("html")).toHaveAttribute("lang", lang);
  // Wait for the folder snapshot before creating a local thread in that folder.
  await expect(page.getByTitle(names[0]!, { exact: true }).first()).toBeAttached();
  await expect(page.locator(".studio-shell")).toHaveCSS("font-size", "18px");
  const editor = page.getByRole("textbox", { name: copy[lang].message, exact: true });
  await saveNote(page, threadTitle);
  await expect(page.getByRole("heading", { name: threadTitle, exact: true })).toBeVisible();
}

const testLocal = test.extend({
  page: async ({ page, context, baseURL }, use) => {
    const origin = new URL(baseURL!).origin;
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
    await context.route("**/*", route => {
      const req = route.request(), url = new URL(req.url());
      if (req.method() === "GET" && url.origin === origin && (url.pathname === "/" || url.pathname.startsWith("/assets/"))) return route.continue();
      errors.push(`Unexpected request: ${req.method()} ${url.origin}${url.pathname}`);
      return route.abort("blockedbyclient");
    });
    await context.routeWebSocket("**/*", socket => { errors.push("Unexpected WebSocket"); socket.close(); });
    await use(page);
    expect(errors).toEqual([]);
  },
});

async function fitsWidth(scope: Locator) {
  const overflow = await scope.evaluate(el => el.scrollWidth - el.clientWidth);
  expect(overflow, `Horizontal overflow in ${scope}`).toBeLessThanOrEqual(1);
}

// A button can fit perfectly while its label is split into unreadable fragments.
async function oneLine(label: Locator) {
  const bounds = await label.evaluate(el => {
    const range = document.createRange();
    range.selectNodeContents(el);
    const lines = Array.from(range.getClientRects()).filter(r => r.width > 0);
    return { count: lines.length, textWidth: range.getBoundingClientRect().width, available: el.getBoundingClientRect().width };
  });
  expect(bounds.count, `Expected one painted line for ${label}`).toBe(1);
  expect(bounds.textWidth).toBeLessThanOrEqual(bounds.available + 1);
}

// Check before a click/focus could scroll a cropped control into view. Checking
// the document alone misses nested scrollports and clipped inspector tabs.
async function reachable(control: Locator) {
  await expect(control).toBeInViewport({ ratio: 0.99 });
  const hit = await control.evaluate(el => {
    const r = el.getBoundingClientRect();
    return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
  });
  expect(hit, `${control} is covered`).toBe(true);
}

for (const [width, height] of sizes) for (const lang of ["en", "ru"] as const) {
  const title = `${width}×${height} ${lang}, UI/code 18px`;
  const text = copy[lang];
  testLocal(`Settings, navigation and palette with long names — ${title}`, async ({ page }, info) => {
    await openStudio(page, lang, width, height);
    if (width < 900) await page.getByRole("button", { name: text.nav, exact: true }).click();
    const nav = page.getByRole("complementary", { name: lang === "ru" ? "Навигация" : "Navigation" });
    // Sidebar uses one-line names by design. Full accessible names and native
    // titles remain available while focus reveals adjacent per-row tools.
    for (const name of [names[1]!, threadTitle]) {
      const row = nav.getByRole("button", { name: new RegExp(`^${name}(?: · .+)?$`) });
      await row.focus();
      await row.scrollIntoViewIfNeeded();
      await reachable(row);
      await expect(row).toHaveAttribute("title", new RegExp(`^${name}`));
      await reachable(row.locator("..").getByRole("button").nth(1));
    }
    await fitsWidth(nav);
    const launcher = nav.getByRole("button", { name: text.settings, exact: true });
    await launcher.click();
    const settings = page.getByRole("dialog", { name: lang === "ru" ? "Настройки" : "Settings", exact: true });
    const narrow = width <= 540;
    const rail = settings.getByRole("tablist", { name: lang === "ru" ? "Разделы настроек" : "Settings sections", exact: true });
    const tabs = rail.getByRole("tab"), panel = settings.getByRole("tabpanel");
    await expect(rail).toHaveAttribute("aria-orientation", narrow ? "horizontal" : "vertical");
    const layout = await settings.evaluate(el => {
      const frame = el.getBoundingClientRect();
      const list = el.querySelector('[role="tablist"]')!.getBoundingClientRect();
      const page = el.querySelector('[role="tabpanel"]:not([hidden])')!.getBoundingClientRect();
      return { dialog: frame.width, content: page.width, gapY: page.top - list.bottom, gapX: page.left - list.right };
    });
    if (narrow) {
      expect(layout.content, "content gets a readable width").toBeGreaterThan(200);
      expect(layout.dialog - layout.content, "content gets the full dialog width except borders").toBeLessThanOrEqual(48);
    } else {
      expect(layout.gapX, "desktop keeps the two panes side by side").toBeGreaterThanOrEqual(-1);
    }
    await expect(tabs.first()).toBeFocused();
    for (const tab of await tabs.all()) {
      await expect(tab).toBeFocused();
      await reachable(tab);
      await expect(tabs.and(settings.locator('[tabindex="0"]'))).toHaveCount(1);
      await expect(tab).toHaveAttribute("aria-selected", "true");
      if (await tab.textContent() === (lang === "ru" ? "Общее и вид" : "General & appearance")) {
        await expect(settings.locator(".ss-preview code")).toHaveCSS("font-size", "18px");
      }
      if (narrow) {
        const label = tab.locator("span");
        await oneLine(label);
        await reachable(label);
        expect(await label.evaluate(el => parseFloat(getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(13);
      }
      if (await tab.textContent() === (lang === "ru" ? "Использование" : "Usage")) {
        const counters = panel.locator("dt");
        await expect(counters).toHaveCount(3);
        for (const counter of await counters.all()) await oneLine(counter);
        if (lang === "ru") await page.screenshot({ path: info.outputPath(`settings-keyboard-${width}-ru.png`), animations: "disabled" });
      }
      const back = settings.getByRole("button", { name: text.close });
      await back.scrollIntoViewIfNeeded();
      await reachable(back);
      await fitsWidth(panel);
      if (await tab.textContent() === text.folders) {
        const select = settings.getByRole("button", { name: `${lang === "ru" ? "Выбрать" : "Select"} ${names[1]}` });
        await expect(select).toBeAttached();
        await fitsWidth(select);
      }
      await tab.press(narrow ? "ArrowRight" : "ArrowDown");
    }
    await expect(tabs.first()).toBeFocused();
    await tabs.first().press(narrow ? "ArrowLeft" : "ArrowUp");
    await expect(tabs.last()).toBeFocused();
    await reachable(tabs.last());
    await page.keyboard.press("Escape");
    await expect(launcher).toBeFocused();
    await page.keyboard.press("Control+k");
    const palette = page.getByRole("dialog", { name: text.palette, exact: true });
    const search = palette.getByRole("combobox");
    await expect(search).toBeFocused();
    await search.fill("Layout");
    await expect(palette.getByRole("option")).toHaveCount(3);
    if (width === 320 && lang === "ru") await page.screenshot({ path: info.outputPath("palette-320-ru.png"), animations: "disabled" });
    // The two folder names differ only in the suffix, and the thread is 80
    // characters. All three must be visually identifiable before selection.
    for (const name of [...names, threadTitle]) {
      const entry = palette.getByRole("option", { name: new RegExp(`^${name} `) });
      await expect(entry).toHaveAttribute("aria-selected", "true");
      const label = entry.getByText(name, { exact: true });
      await fitsWidth(label);
      await reachable(entry);
      await expect(search).toBeFocused();
      await search.press("ArrowDown");
    }
    await fitsWidth(palette.getByRole("listbox"));
    await search.press("Escape");
    await expect(launcher).toBeFocused();
    if (width < 900) {
      await page.keyboard.press("Escape");
      await expect(page.getByRole("button", { name: text.nav, exact: true })).toBeFocused();
    }
  });

  testLocal(`Inspector keeps selected tab, close and filters visible — ${title}`, async ({ page }, info) => {
    await openStudio(page, lang, width, height);
    // W046-12: the Diff tab opens from the task menu; focus returns to the `···` button.
    const diffLauncher = page.getByRole("button", { name: lang === "ru" ? "Меню задачи" : "Task menu", exact: true });
    await openDiff(page, lang);
    const pane = page.locator("#studio-inspector");
    await expect(pane.getByRole("region", { name: text.diffView, exact: true })).toBeVisible();
    await fitsWidth(pane.getByRole("tabpanel"));
    await reachable(pane.getByRole("button", { name: text.hide }));
    await page.keyboard.press("Escape");
    await expect(diffLauncher).toBeFocused();
    await page.getByRole("button", { name: text.active }).click();
    await pane.getByRole("button", { name: /^Studio\b/ }).click();
    const panel = pane.getByRole("tabpanel", { name: "Studio", exact: true });
    const filters = panel.getByRole("group", { name: text.filter });
    const selected = pane.getByRole("tab", { name: "Studio", selected: true });
    // No click on the tab first: Chromium would auto-scroll on our behalf.
    await reachable(selected);
    await reachable(pane.getByRole("button", { name: lang === "ru" ? "Закрыть вкладку «Studio»" : "Close Studio", exact: true }));
    await fitsWidth(filters);
    await fitsWidth(panel);
    const thought = filters.getByRole("button", { name: text.thought, exact: true });
    await reachable(thought);
    await thought.click();
    await expect(thought).toHaveAttribute("aria-pressed", "true");
    if (width === 320 && lang === "ru") await page.screenshot({ path: info.outputPath("inspector-320-ru.png"), animations: "disabled" });
  });
}

testLocal("Settings keeps section, tab stops and translated IDs when the dialog changes orientation", async ({ page }) => {
  await openStudio(page, "en", 800, 600);
  const launcher = page.getByRole("button", { name: "Settings", exact: true });
  await launcher.click();
  const dialog = page.getByRole("dialog", { name: /^(Settings|Настройки)$/ });
  const list = dialog.getByRole("tablist"), current = list.getByRole("tab", { selected: true }), panel = dialog.getByRole("tabpanel");
  await list.getByRole("tab", { name: "Appearance" }).click();
  const appearanceId = await current.getAttribute("id"), appearancePanel = await panel.getAttribute("id");
  await current.press("End");
  const dataId = await current.getAttribute("id"), dataPanel = await panel.getAttribute("id");
  for (const width of [540, 320, 541, 360]) {
    await page.setViewportSize({ width, height: 640 });
    await expect(list).toHaveAttribute("aria-orientation", width <= 540 ? "horizontal" : "vertical");
    await expect(current).toHaveAccessibleName("Data & diagnostics");
    await expect(current).toHaveAttribute("id", dataId!);
    await expect(current).toHaveAttribute("aria-controls", dataPanel!);
    await expect(panel).toHaveAttribute("aria-labelledby", dataId!);
    await expect(current).toBeFocused();
    await reachable(current);
  }
  await list.getByRole("tab", { name: "Appearance" }).click();
  const language = dialog.getByRole("combobox", { name: "Interface language", exact: true });
  await language.focus();
  await language.selectOption("ru");
  await expect(dialog.getByRole("combobox", { name: "Язык интерфейса", exact: true })).toBeFocused();
  await expect(current).toHaveAccessibleName("Общее и вид");
  await expect(current).toHaveAttribute("id", appearanceId!);
  await expect(current).toHaveAttribute("aria-controls", appearancePanel!);
  await expect(panel).toHaveAccessibleName("Общее и вид");
  await expect(panel).toHaveAttribute("id", appearancePanel!);
  await expect(panel).toHaveAttribute("aria-labelledby", appearanceId!);
  const close = dialog.getByRole("button", { name: /Назад к работе/ });
  await close.focus();
  await page.keyboard.press("Shift+Tab");
  expect(await dialog.evaluate(el => el.contains(document.activeElement) && document.activeElement !== el)).toBe(true);
  await page.keyboard.press("Tab");
  await expect(close).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Настройки", exact: true })).toBeFocused();
});

testLocal("Compact inspector falls back to navigation when its launcher is removed; approvals keep focus", async ({ page }) => {
  await openStudio(page, "en", 320, 568);
  const launcher = page.getByRole("button", { name: copy.en.nav, exact: true });
  await launcher.click();
  const nav = page.getByRole("dialog", { name: "Navigation", exact: true });
  await nav.getByRole("button", { name: "Nodes and diagnostics", exact: true }).click();
  await expect(nav).toHaveCount(0); // the command unmounted its drawer
  const inspector = page.getByRole("dialog", { name: "Inspector", exact: true });
  await expect(inspector.getByRole("tab", { name: "Nodes", selected: true })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(launcher).toBeFocused();

  await launcher.click();
  await nav.getByRole("button", { name: `Unlink folder “${names[0]}”`, exact: true }).focus();
  await page.keyboard.press("Enter");
  const request = page.getByRole("group", { name: "Unlink folder?", exact: true });
  await expect(nav).toHaveCount(0);
  await expect(request).toBeFocused(); // don't focus the rail or an approval decision
});
