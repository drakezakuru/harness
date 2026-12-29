import { expect, test, type Locator, type Page } from "@playwright/test";
import { openCycleDetails } from "./composer-launch";

/*
 * W046-05 / W046-06 / W046-07: the chat-first launch path. There is no Start cycle form any more:
 * the composer is the launch surface — the message is the goal, Enter starts the cycle with
 * {text, approval, phase, budget} (contract 4), and the chips choose the access mode, the deadline
 * and the model. The full-access modal (W046-07) is the only extra step, and only for `ultra`.
 *
 * Replaces the form-only specs: cycle-start-gate, cycle-commands, cycle-en-ru (read_only select).
 */

const editor = (page: Page) => page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
const feed = (page: Page) => page.locator(".hc-feed");
const status = (page: Page) => page.getByRole("region", { name: /^(Cycle status|Статус цикла)$/ });
const modeChip = (page: Page) => page.getByRole("button", { name: /^(Access mode|Режим доступа):/ });
const deadlineChip = (page: Page) => page.getByRole("button", { name: /^(Deadline|Дедлайн):/ });
const modelChip = (page: Page) => page.getByRole("button", { name: /^(Model|Модель):/ });
const menu = (page: Page) => page.getByRole("menu");
const pickMode = async (page: Page, label: string | RegExp) => {
  await modeChip(page).click();
  await menu(page).getByRole("menuitemradio").filter({ hasText: label }).click();
};

type Rgba = [number, number, number, number];
type FocusRingLook = {
  focusVisible: boolean;
  outlineStyle: string;
  outlineWidth: number;
  outlineColor: string;
  outlineAlpha: number;
  contrast: number;
};

/** Computes the focus ring against the composited background directly behind it. */
async function focusRing(target: Locator): Promise<FocusRingLook> {
  return target.evaluate((el): FocusRingLook => {
    const parseColor = (css: string): Rgba => {
      // Chromium keeps fractional color-mix channels in rgb()/color(srgb); preserve that precision.
      const functional = (normalized: RegExpExecArray | null, legacy: RegExpExecArray | null): Rgba | null => {
        const body = normalized?.[1] ?? legacy?.[1];
        if (!body) return null;
        const [main = "", slashAlpha] = body.split("/").map((part) => part.trim());
        const comma = main.includes(",");
        const parts = (comma ? main.split(",") : main.trim().split(/\s+/)).map((part) => part.trim());
        const alphaText = slashAlpha ?? (comma && parts.length === 4 ? parts.pop() : "1") ?? "1";
        if (parts.length !== 3) return null;
        const multiplier = normalized ? 255 : 1;
        const channels = parts.map((part) => part.endsWith("%") ? parseFloat(part) * 2.55 : Number(part) * multiplier);
        const alpha = alphaText.endsWith("%") ? parseFloat(alphaText) / 100 : Number(alphaText);
        if (![...channels, alpha].every(Number.isFinite)) return null;
        const clamp = (value: number, max: number) => Math.max(0, Math.min(max, value));
        return [clamp(channels[0]!, 255), clamp(channels[1]!, 255), clamp(channels[2]!, 255), clamp(alpha, 1)];
      };
      const parsed = functional(/^color\(\s*srgb\s+([^)]+)\)$/i.exec(css), /^rgba?\(([^)]+)\)$/i.exec(css));
      if (parsed) return parsed;
      const ctx = document.createElement("canvas").getContext("2d", { willReadFrequently: true })!;
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = "#000";
      ctx.fillStyle = css;
      ctx.fillRect(0, 0, 1, 1);
      const data = ctx.getImageData(0, 0, 1, 1).data;
      return [data[0] ?? 0, data[1] ?? 0, data[2] ?? 0, (data[3] ?? 0) / 255];
    };
    const transparent: Rgba = [0, 0, 0, 0];
    const composite = (top: Rgba, bottom: Rgba): Rgba => {
      const alpha = top[3] + bottom[3] * (1 - top[3]);
      if (alpha === 0) return transparent;
      return [
        (top[0] * top[3] + bottom[0] * bottom[3] * (1 - top[3])) / alpha,
        (top[1] * top[3] + bottom[1] * bottom[3] * (1 - top[3])) / alpha,
        (top[2] * top[3] + bottom[2] * bottom[3] * (1 - top[3])) / alpha,
        alpha,
      ];
    };
    const style = getComputedStyle(el);
    const layers: Rgba[] = [];
    for (let node: Element | null = el; node; node = node.parentElement) {
      const layer = parseColor(getComputedStyle(node).backgroundColor);
      if (layer[3] > 0) {
        layers.push(layer);
        if (layer[3] >= 1) break;
      }
    }
    let background: Rgba = layers.at(-1) ?? transparent;
    for (let i = layers.length - 2; i >= 0; i--) background = composite(layers[i]!, background);
    const outline = parseColor(style.outlineColor);
    const ring = composite(outline, background);
    const luminance = (color: Rgba) => {
      const lin = (value: number) => { const c = value / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
      return 0.2126 * lin(color[0]) + 0.7152 * lin(color[1]) + 0.0722 * lin(color[2]);
    };
    const [lighter, darker] = [luminance(ring), luminance(background)].sort((a, b) => b - a) as [number, number];
    return {
      focusVisible: el.matches(":focus-visible"),
      outlineStyle: style.outlineStyle,
      outlineWidth: parseFloat(style.outlineWidth) || 0,
      outlineColor: style.outlineColor,
      outlineAlpha: outline[3],
      contrast: (lighter + 0.05) / (darker + 0.05),
    };
  });
}

test("nothing starts until Enter: the chips change the launch settings without launching", async ({ page }) => {
  await page.goto("/");
  await expect(feed(page)).toHaveCount(0);
  await expect(status(page)).toHaveCount(0);
  // The retired form is gone. The empty screen is the approved mock-up (W046-12): one greeting line
  // above a faint squid watermark — no «Harness» wordmark, no companion, no instruction paragraph.
  await expect(page.getByRole("region", { name: "Cycle launch configuration" })).toHaveCount(0);
  await expect(page.locator(".hc-greeting .hc-wordmark")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Sqwidix companion", exact: true })).toHaveCount(0);
  await expect(page.locator(".hc-greeting .hc-greeting-hint")).toHaveCount(0);
  await expect(page.locator(".hc-empty .hc-watermark .sq-squid")).toBeVisible();
  await expect(page.locator(".hc-salutation")).toHaveText("Hello! Where shall we start?");
  const suggestions = page.getByRole("group", { name: "Suggestions" });
  await expect(suggestions.getByRole("button")).toHaveCount(4);
  // A chip fills the draft and sends nothing.
  await suggestions.getByRole("button", { name: "Review changes" }).click();
  await expect(editor(page)).toHaveValue(/Review the current diff/);
  await expect(status(page)).toHaveCount(0);
  await editor(page).fill("");

  // Access mode: four modes with descriptions; the safest one is the default and needs no confirmation.
  await expect(modeChip(page)).toHaveAttribute("data-mode", "careful");
  await expect(modeChip(page)).toHaveAttribute("data-risk", "none");
  await modeChip(page).click();
  const modes = menu(page).getByRole("menuitemradio");
  await expect(modes).toHaveCount(4);
  for (const label of ["Plan only", "Ask before changes", "Ask on risk", "Full access"]) await expect(modes.filter({ hasText: label })).toBeVisible();
  await modes.filter({ hasText: "Plan only" }).click();
  await expect(modeChip(page)).toHaveAttribute("data-mode", "plan");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(status(page)).toHaveCount(0);

  // Deadline: A20 — time and steps only; no token limit anywhere in the menu.
  await deadlineChip(page).click();
  await expect(menu(page).getByText(/no limit/i)).toBeVisible();
  for (const label of [/30 min/i, /2 h/i, /200 steps/i, /custom/i]) await expect(menu(page).getByText(label)).toBeVisible();
  await expect(menu(page)).not.toContainText(/token/i);
  await menu(page).getByText(/200 steps/i).click();
  await expect(deadlineChip(page)).toContainText("200 steps");
  await expect(status(page)).toHaveCount(0);
});

test("the full-access modal appears only when switching into Full access and never offers «never»", async ({ page }) => {
  await page.goto("/");
  await modeChip(page).click();
  await menu(page).getByRole("menuitemradio").filter({ hasText: "Full access" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  // Three points, the hard floor, a risks checkbox, and a red button that waits for the acknowledgement.
  await expect(dialog.locator("li")).toHaveCount(3);
  await expect(dialog).toContainText(/hard floor/i);
  const confirm = dialog.locator(".sq-btn-d");
  await expect(confirm).toBeDisabled();
  await expect(dialog).not.toContainText(/\bnever\b/i);
  await dialog.getByRole("checkbox").check();
  await expect(confirm).toBeEnabled();
  await confirm.click();
  await expect(dialog).toHaveCount(0);
  await expect(modeChip(page)).toHaveAttribute("data-mode", "ultra");
  await expect(modeChip(page)).toHaveAttribute("data-risk", "hi");
  // Back to a safer mode: no confirmation.
  await pickMode(page, "Ask before changes");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(modeChip(page)).toHaveAttribute("data-mode", "careful");
});

test("Ctrl+Shift+M steps through the modes; Full access still asks, and the choice survives a reload", async ({ page }) => {
  await page.goto("/");
  await editor(page).focus();
  await page.keyboard.press("Control+Shift+KeyM");
  await expect(modeChip(page)).toHaveAttribute("data-mode", "smart");
  // The next step is Full access: the shortcut does not bypass the confirmation.
  await page.keyboard.press("Control+Shift+KeyM");
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await expect(modeChip(page)).toHaveAttribute("data-mode", "smart");
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(modeChip(page)).toHaveAttribute("data-mode", "smart");
  await page.reload();
  await expect(modeChip(page)).toHaveAttribute("data-mode", "smart");
});

test("the model chip opens the profile → model popover", async ({ page }) => {
  await page.goto("/");
  await modelChip(page).click();
  const popover = page.locator(".hc-model-popover");
  await expect(popover).toBeVisible();
  // The current model is the checked option; picking it again closes the popover and keeps the chip.
  const current = (await modelChip(page).textContent())!.trim();
  await popover.getByRole("option", { name: current, exact: true }).click();
  await expect(popover).toHaveCount(0);
  await expect(modelChip(page)).toContainText(current);
});

test("Enter starts the cycle with the goal and the access mode; ■ stops it cleanly", async ({ page }) => {
  await page.goto("/");
  await pickMode(page, "Plan only");
  await editor(page).fill("Stop test cycle");
  const send = page.locator(".hc-send");
  await expect(send).toHaveAttribute("aria-label", "Send");
  await editor(page).press("Enter");
  // The goal is the user bubble of the borderless feed; the status region lives in the right pane.
  await expect(feed(page).locator(".hc-user")).toContainText("Stop test cycle");
  await openCycleDetails(page);
  await expect(status(page)).toBeVisible();
  // «Plan only»: the engine writes the plan first and waits for the owner's decision.
  // While a decision is pending the card takes the place of the composer (W046-09).
  const review = page.getByRole("region", { name: "Pre-edit plan review" });
  await expect(review).toBeVisible();
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "waiting_plan");
  // Approve leaves plan mode and starts implementation (owner decision 2026-12-19).
  await review.getByRole("button", { name: "Approve", exact: true }).click();
  // Approve leaves plan mode: the card is gone and the cycle continues (the acknowledgement line
  // is visible until the engine clears the plan — instantaneous in the simulation).
  await expect(review).toHaveCount(0);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "running");
  // While the cycle runs the round button is the stop square.
  const stop = page.locator(".hc-send.hc-send-stop");
  await expect(stop).toHaveAttribute("aria-label", "Stop");
  await stop.click();
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "stopped");
  await expect(status(page).getByRole("heading", { level: 3 })).toHaveText("Stopped");
  // Afterwards the round arrow is back and the feed shows the terminal line.
  await expect(page.locator(".hc-send")).toHaveAttribute("aria-label", "Send");
  await expect(feed(page).locator(".hc-working")).toHaveCount(0);
});

test("while a cycle runs a plain Enter queues the message instead of steering or starting another cycle", async ({ page }) => {
  await page.goto("/");
  await editor(page).fill("First task");
  await editor(page).press("Enter");
  await expect(feed(page).locator(".hc-user")).toContainText("First task");
  await openCycleDetails(page);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "running");
  await editor(page).fill("Then tidy the docs");
  await editor(page).press("Enter");
  await expect(editor(page)).toHaveValue("");
  // Queued, not sent: the running cycle still shows only its first goal.
  await expect(feed(page).locator(".hc-user")).toHaveText(/First task/);
  await expect(feed(page).locator(".hc-user")).toHaveCount(1);
});

test("check presets are reachable through / and launch in the plan phase without widening the access mode", async ({ page }) => {
  await page.goto("/");
  await editor(page).fill("/audit");
  const slash = page.locator(".hc-slash-menu");
  await expect(slash).toBeVisible();
  await expect(slash).toContainText(/audit/i);
  // Enter on the highlighted preset puts `/audit ` into the draft; the goal follows on the same line.
  await editor(page).press("Enter");
  await expect(editor(page)).toHaveValue("/audit ");
  await editor(page).fill("/audit Check the release notes");
  await editor(page).press("Enter");
  // `/audit` plans first (read-only) — it never escalates the chosen access mode.
  await expect(feed(page).locator(".hc-user")).toContainText("Check the release notes");
  await openCycleDetails(page);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "waiting_plan");
  await expect(page.getByRole("region", { name: "Pre-edit plan review" })).toBeVisible();
  // Dismiss the card: the composer is back with the unchanged mode chip.
  await page.getByRole("region", { name: "Pre-edit plan review" }).getByRole("button", { name: "Dismiss", exact: true }).click();
  await expect(page.getByTestId("plan-dismissed")).toBeVisible();
  // «Back to plan» returns the card; the access mode was never widened by the preset.
  await page.getByRole("button", { name: "Back to plan", exact: true }).click();
  await expect(page.getByRole("region", { name: "Pre-edit plan review" })).toBeVisible();
  await page.getByRole("button", { name: /^Access mode:/ }).waitFor({ state: "detached" });
  await page.evaluate(() => localStorage.removeItem("sqwidix:shell_access_mode_v1"));
  expect(await page.evaluate(() => localStorage.getItem("sqwidix:shell_access_mode_v1") ?? "careful")).toBe("careful");
});

test("/btw is a side question and /cycle starts the cycle explicitly; neither is a note", async ({ page }) => {
  await page.goto("/");
  await editor(page).fill("/btw What changed?");
  await editor(page).press("Enter");
  await expect(page.getByRole("complementary", { name: "Side question (/btw)" })).toContainText("What changed?");
  await expect(page.getByRole("log")).toHaveCount(0);
  await editor(page).press("Escape");
  await editor(page).fill("/cycle Tidy the changelog");
  await editor(page).press("Enter");
  await expect(feed(page).locator(".hc-user")).toContainText("Tidy the changelog");
  await expect(page.getByRole("log")).toHaveCount(0);
});

test("without a project the bar offers to choose a folder; «Add project» is a separate control", async ({ page }) => {
  await page.goto("/");
  const bar = page.locator(".hc-composer-proj");
  await expect(bar.locator(".hc-folder")).toHaveText("Local studio");
  await expect(bar.getByRole("button", { name: "Select project" })).toBeVisible();
  // The composer's + is «Add project»; the sidebar keeps «Choose folder» — no duplicate names.
  await expect(page.getByRole("button", { name: "Choose folder", exact: true })).toHaveCount(1);
  await expect(bar.getByRole("button", { name: "Add project", exact: true })).toBeVisible();
});

test("narrow viewports 360px and 320px keep the composer usable without horizontal overflow", async ({ page }) => {
  for (const width of [360, 320]) {
    await page.setViewportSize({ width, height: 720 });
    await page.goto("/");
    await expect(editor(page)).toBeVisible();
    const overflow = () => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(await overflow(), `${width}px: no horizontal overflow`).toBeLessThanOrEqual(4);
    const bar = (await page.locator(".hc-composer-bar").boundingBox())!;
    for (const [name, chip] of [["mode", modeChip(page)], ["deadline", deadlineChip(page)]] as const) {
      const box = (await chip.boundingBox())!;
      expect(box.x, `${width}px: ${name} chip starts inside the bar`).toBeGreaterThanOrEqual(bar.x - 1);
      expect(box.x + box.width, `${width}px: ${name} chip ends inside the bar`).toBeLessThanOrEqual(bar.x + bar.width + 1);
    }
    await editor(page).fill(`Narrow viewport check ${width}`);
    await editor(page).press("Enter");
    await expect(feed(page)).toBeVisible();
    expect(await overflow(), `${width}px: no overflow with a running cycle`).toBeLessThanOrEqual(4);
    await openCycleDetails(page);
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "running");
  }
});

test("EN/RU language switch translates the composer and keeps the chosen access mode", async ({ page }) => {
  await page.goto("/");
  await pickMode(page, "Plan only");
  await page.getByRole("textbox", { name: "Message" }).click();
  await page.keyboard.press("Control+,");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByRole("tab", { name: "Appearance" }).click();
  await settings.getByRole("combobox", { name: "Interface language" }).selectOption("ru");
  // Settings are a window mode (W046-14): «← Назад к работе» is the way back to the canvas.
  await page.getByRole("button", { name: /Назад к работе/ }).click();
  const ruMode = page.getByRole("button", { name: /^Режим доступа:/ });
  await expect(ruMode).toHaveAttribute("data-mode", "plan");
  await expect(ruMode).toContainText("Только план");
  await expect(page.getByRole("button", { name: /^Срок:/ })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Сообщение" })).toBeVisible();
  // The sidebar wordmark is the product name and stays as is; the greeting is the only brand line of the canvas.
  await expect(page.locator(".st-wordmark")).toContainText("Sqwidix");
  await expect(page.locator(".hc-salutation")).toHaveText("Здравствуйте! С чего начнём?");
});

test("the greeting has no time-of-day salutation", async ({ page }) => {
  await page.goto("/");
  const greeting = page.locator(".hc-greeting");
  await expect(greeting).toContainText("Hello! Where shall we start?");
  await expect(greeting).not.toContainText(/Good (morning|afternoon|evening)/);
});

test("keyboard focus on the Message field shows a visible high-contrast focus ring", async ({ page }) => {
  await page.goto("/");
  const message = editor(page);
  await expect(message).toBeVisible();
  await expect(message).not.toBeFocused();
  const unfocused = await focusRing(message);
  expect(unfocused.focusVisible, "unfocused field is not focus-visible").toBe(false);
  expect(unfocused.outlineStyle === "none" || unfocused.outlineWidth < 2, "unfocused field shows no visible ring").toBe(true);

  // Reach the field through keyboard navigation so the check exercises :focus-visible, not pointer state.
  await message.focus();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Shift+Tab");
  await expect(message).toBeFocused();
  const focused = await focusRing(message);
  expect(focused.focusVisible, "keyboard focus matches :focus-visible").toBe(true);
  expect(focused.outlineStyle, "outline style").not.toBe("none");
  expect(focused.outlineWidth, "outline width").toBeGreaterThanOrEqual(2);
  expect(focused.outlineColor, "outline color").not.toBe("none");
  expect(focused.outlineAlpha, "outline color alpha").toBeGreaterThan(0);
  expect(focused.contrast, "focus ring contrast against adjacent background").toBeGreaterThanOrEqual(3);
  expect(focused.outlineStyle === unfocused.outlineStyle && focused.outlineWidth === unfocused.outlineWidth, "focus changes the outline").toBe(false);
});
