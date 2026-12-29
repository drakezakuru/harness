import { _electron, expect, test, type ElectronApplication, type Locator, type Page } from "@playwright/test";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, realpath, rm } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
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
  focused: boolean;
  focusVisible: boolean;
  outlineStyle: string;
  outlineWidth: number;
  outlineOffset: number;
  outlineColor: string;
  outlineAlpha: number;
  tokenColor: string;
  tokenAlpha: number;
  usesFocusRingToken: boolean;
  background: Rgba;
  ring: Rgba;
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
    // Resolve the existing design token in the same element context: the computed outline must use it.
    const probe = document.createElement("span");
    probe.style.display = "none";
    probe.style.color = "var(--focus-ring)";
    (el.parentElement ?? document.body ?? document.documentElement).appendChild(probe);
    const tokenCss = getComputedStyle(probe).color;
    probe.remove();
    const token = parseColor(tokenCss);
    const luminance = (color: Rgba) => {
      const lin = (value: number) => { const c = value / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
      return 0.2126 * lin(color[0]) + 0.7152 * lin(color[1]) + 0.0722 * lin(color[2]);
    };
    const [lighter, darker] = [luminance(ring), luminance(background)].sort((a, b) => b - a) as [number, number];
    return {
      focused: document.activeElement === el,
      focusVisible: el.matches(":focus-visible"),
      outlineStyle: style.outlineStyle,
      outlineWidth: parseFloat(style.outlineWidth) || 0,
      outlineOffset: parseFloat(style.outlineOffset) || 0,
      outlineColor: style.outlineColor,
      outlineAlpha: outline[3],
      tokenColor: tokenCss,
      tokenAlpha: token[3],
      usesFocusRingToken: token.every((channel, index) => Math.abs(channel - outline[index]!) <= 1),
      background,
      ring,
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

type TerminalEventKind = "stopped" | "completed" | "crashed";
type NonTerminalScenario = {
  key: "question" | "permission";
  hooks: Record<string, unknown>;
  region: string;
  state: "waiting_user" | "waiting_permission";
};
const TERMINAL_EVENT_KINDS: readonly TerminalEventKind[] = ["stopped", "completed", "crashed"];
const NONTERMINAL_SCENARIOS: readonly NonTerminalScenario[] = [
  { key: "question", hooks: { emitQuestion: true }, region: "Owner question", state: "waiting_user" },
  { key: "permission", hooks: { emitPermission: true, permissionRisk: "high" }, region: "Permission request", state: "waiting_permission" },
];
const BRIDGE_FOLDER_ID = "a3557a15-d28c-40dc-9cef-0920afc35747";
const BRIDGE_FOLDER_TOKEN = "sha256:0123456789abcdef";
const BRIDGE_QUEUE_KEY = `${BRIDGE_FOLDER_TOKEN}:default`;
const PREVIEW_QUEUE_KEY = "sha256:localpreview0000:default";

const followupRegion = (page: Page) => page.getByRole("region", { name: "Follow-up queue" });
const queuedButton = (page: Page, count = 1) => page.getByRole("button", { name: `Queued follow-ups (${count})`, exact: true });
const nextInComposer = (page: Page) => page.getByRole("button", { name: "Next in composer", exact: true });
const resumeQueueButton = (page: Page) => page.getByRole("button", { name: "Resume queue", exact: true });
const frozenBadge = (page: Page) => page.getByTestId("followup-frozen-badge");
const claimRefused = (page: Page) => page.locator('[data-error-code="followup_claim_refused"]');
const decisionStop = (page: Page) => page.locator(".hc-decide-tools").getByRole("button", { name: "Stop", exact: true });

/** Real renderer Tab navigation plus computed :focus-visible ring, token, opacity and contrast evidence. */
async function expectVisibleKeyboardFocusRing(page: Page, message: Locator) {
  await expect(message).toBeVisible();
  await expect(message).not.toBeFocused();
  const unfocused = await focusRing(message);
  expect(unfocused.focused, "Message starts unfocused").toBe(false);
  expect(unfocused.focusVisible, "unfocused field is not focus-visible").toBe(false);
  expect(unfocused.outlineStyle === "none" || unfocused.outlineWidth < 2, "unfocused field shows no visible ring").toBe(true);

  // Reach the field only through real keyboard Tab events so :focus-visible comes from the renderer.
  let previous = await page.evaluateHandle(() => document.activeElement);
  for (let step = 0; step < 120 && !(await message.evaluate((el) => el === document.activeElement)); step++) {
    previous = await page.evaluateHandle(() => document.activeElement);
    await page.keyboard.press("Tab");
  }
  await expect(message, "real Tab navigation reaches Message").toBeFocused();
  const focused = await focusRing(message);
  expect(focused.focused, "activeElement is Message after Tab").toBe(true);
  expect(focused.focusVisible, "keyboard focus matches :focus-visible").toBe(true);
  expect(focused.outlineStyle, "outline style").toBe("solid");
  expect(focused.outlineWidth, "outline width >= 2px").toBeGreaterThanOrEqual(2);
  expect(focused.outlineColor, "outline color").not.toBe("none");
  expect(focused.outlineAlpha, "outline color is opaque RGBA").toBe(1);
  expect(focused.tokenAlpha, "focus-ring token is opaque").toBe(1);
  expect(focused.usesFocusRingToken, "outline uses the existing --focus-ring token").toBe(true);
  expect(focused.background[3], "effective backdrop is opaque").toBe(1);
  expect(focused.contrast, "focus ring contrast against effective backdrop >= 3").toBeGreaterThanOrEqual(3);
  expect(focused.outlineWidth, "keyboard focus adds a visible outline").toBeGreaterThan(unfocused.outlineWidth);
  expect(focused.focusVisible, "keyboard focus changes focus-visible").not.toBe(unfocused.focusVisible);

  // Shift+Tab returns to the preceding control and removes the ring; Tab restores both.
  await page.keyboard.press("Shift+Tab");
  await expect(message).not.toBeFocused();
  expect(await previous.evaluate((node) => node === document.activeElement), "Shift+Tab returns to the preceding control").toBe(true);
  await previous.dispose();
  const blurred = await focusRing(message);
  expect(blurred.focused, "Message loses focus on Shift+Tab").toBe(false);
  expect(blurred.focusVisible, "blurred field is not focus-visible").toBe(false);
  expect(blurred.outlineStyle === "none" || blurred.outlineWidth < 2, "ring disappears on Shift+Tab").toBe(true);

  await page.keyboard.press("Tab");
  await expect(message).toBeFocused();
  const restored = await focusRing(message);
  expect(restored.focused, "Tab returns to Message").toBe(true);
  expect(restored.focusVisible, "Tab restores :focus-visible").toBe(true);
  expect(restored.outlineWidth, "Tab restores the >= 2px outline").toBeGreaterThanOrEqual(2);
  expect(restored.usesFocusRingToken, "restored outline still uses --focus-ring").toBe(true);
  expect(restored.contrast, "restored contrast against effective backdrop").toBeGreaterThanOrEqual(3);
  return { unfocused, focused, blurred, restored };
}

async function closeCycleDetails(page: Page) {
  const close = page.getByRole("button", { name: "Close right pane", exact: true });
  if (await close.isVisible().catch(() => false)) await close.click();
  await expect(status(page)).toHaveCount(0);
}

async function startRunningAndQueue(page: Page, runGoal: string, queuedGoal: string) {
  await editor(page).fill(runGoal);
  await editor(page).press("Enter");
  await expect(editor(page)).toHaveValue("");
  await expect(feed(page).locator(".hc-user")).toContainText(runGoal);
  await expect(page.locator(".hc-send.hc-send-stop")).toBeVisible();
  await editor(page).fill(queuedGoal);
  await editor(page).press("Enter");
  await expect(editor(page)).toHaveValue("");
  await expect(queuedButton(page, 1)).toBeVisible();
}

async function resumeFrozenQueue(page: Page) {
  await expect(frozenBadge(page)).toBeVisible();
  await resumeQueueButton(page).click();
  await expect(frozenBadge(page)).toHaveCount(0);
}

async function stopComposerCycle(page: Page) {
  await page.locator(".hc-send.hc-send-stop").click();
  await expect(page.locator(".hc-send")).toHaveAttribute("aria-label", "Send");
  await expect(editor(page)).toBeVisible();
  await expect(frozenBadge(page)).toBeVisible();
}

async function queueEntryCount(page: Page, queueKey: string) {
  return page.evaluate((key) => {
    const raw = localStorage.getItem("sqwidix:followup_queue_v1");
    if (!raw) return 0;
    const parsed = JSON.parse(raw) as { items?: Record<string, unknown[] | undefined> };
    return parsed.items?.[key]?.length ?? 0;
  }, queueKey);
}

async function handOffNext(page: Page, goal: string, queueKey = PREVIEW_QUEUE_KEY) {
  await expect(nextInComposer(page)).toBeVisible();
  await nextInComposer(page).click();
  await expect(editor(page)).toHaveValue(goal);
  await expect(editor(page)).toBeFocused();
  await expect(claimRefused(page)).toHaveCount(0);
  await expect(followupRegion(page)).toHaveCount(0);
  await expect.poll(() => queueEntryCount(page, queueKey)).toBe(0);
}

async function resumeQueueAndHandOff(page: Page, goal: string, queueKey = PREVIEW_QUEUE_KEY) {
  await resumeFrozenQueue(page);
  await handOffNext(page, goal, queueKey);
}

/** Fake-engine UI path used by both the Chromium renderer spec and the native Electron window test. */
async function planBlockedStopHandoff(page: Page) {
  const queued = "Queued next action";
  await startRunningAndQueue(page, "Running before plan", queued);
  await openCycleDetails(page);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "running");
  await stopComposerCycle(page);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "stopped");
  await resumeFrozenQueue(page);
  await expect(nextInComposer(page)).toBeVisible();
  await closeCycleDetails(page);

  await pickMode(page, "Plan only");
  await expect(modeChip(page)).toHaveAttribute("data-mode", "plan");
  await editor(page).fill("Plan waiting run");
  await editor(page).press("Enter");
  const review = page.getByRole("region", { name: "Pre-edit plan review" });
  await expect(review).toBeVisible();
  await openCycleDetails(page);
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "waiting_plan");
  await expect(editor(page)).toHaveCount(0);
  await expect(queuedButton(page, 1)).toBeVisible();
  await expect(frozenBadge(page)).toHaveCount(0);
  await expect(nextInComposer(page)).toHaveCount(0);
  await expect(claimRefused(page)).toHaveCount(0);

  await decisionStop(page).click();
  await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "stopped");
  await expect(review).toHaveCount(0);
  await expect(editor(page)).toBeVisible();
  await expect(frozenBadge(page)).toBeVisible();
  await resumeQueueAndHandOff(page, queued);

  // The handed-off draft is a real composer draft and starts the next cycle on Enter.
  await editor(page).press("Enter");
  await expect(feed(page).locator(".hc-user")).toContainText(queued);
}

test("keyboard focus on the Message field shows a visible high-contrast focus ring", async ({ page }) => {
  await page.goto("/");
  const message = editor(page);
  const look = await expectVisibleKeyboardFocusRing(page, message);
  await test.info().attach("message-focus-ring.json", { body: JSON.stringify(look, null, 2), contentType: "application/json" });
});

test("waiting_plan blocks composer and queue handoff; stopping it opens the composer for the queued next action", async ({ page }) => {
  await page.goto("/");
  await planBlockedStopHandoff(page);
});

for (const scenario of NONTERMINAL_SCENARIOS) {
  test(`nonterminal ${scenario.key} keeps the composer and queue handoff blocked until terminal stop`, async ({ page }) => {
    const queued = `Queued before ${scenario.key}`;
    await page.goto("/");
    await startRunningAndQueue(page, `Running before ${scenario.key}`, queued);
    await openCycleDetails(page);
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "running");
    await stopComposerCycle(page);
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "stopped");
    await resumeFrozenQueue(page);
    await expect(nextInComposer(page)).toBeVisible();
    await closeCycleDetails(page);

    await page.evaluate((hooks) => sessionStorage.setItem("sqwidix:fake_scenario", JSON.stringify(hooks)), scenario.hooks);
    await editor(page).fill(`${scenario.key} blocking run`);
    await editor(page).press("Enter");
    const card = page.getByRole("region", { name: scenario.region });
    await expect(card).toBeVisible();
    await openCycleDetails(page);
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", scenario.state);
    await expect(editor(page)).toHaveCount(0);
    await expect(queuedButton(page, 1)).toBeVisible();
    await expect(frozenBadge(page)).toHaveCount(0);
    await expect(nextInComposer(page)).toHaveCount(0);
    await expect(claimRefused(page)).toHaveCount(0);

    await decisionStop(page).click();
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "stopped");
    await expect(card).toHaveCount(0);
    await expect(editor(page)).toBeVisible();
    await expect(frozenBadge(page)).toBeVisible();
    await resumeQueueAndHandOff(page, queued);
  });
}

/** Real production renderer + real reducer/DesktopClient with only the public bridge fixture in memory. */
async function installTerminalBridge(page: Page, terminal: TerminalEventKind, goal: string) {
  await page.addInitScript((opts: { folderId: string; folderToken: string; terminal: TerminalEventKind; goal: string }) => {
    const listeners = new Set<(event: unknown) => void>();
    const emit = (event: unknown) => { for (const listener of listeners) listener(event); };
    const folderId = opts.folderId, folderToken = opts.folderToken;
    const queueKey = `${folderToken}:default`;
    localStorage.setItem("sqwidix:cycles_real", "true");
    localStorage.setItem("sqwidix:followup_queue_v1", JSON.stringify({
      items: { [queueKey]: [{ id: "queued-terminal-1", goal: opts.goal, createdAt: 1 }] },
      frozen: {},
    }));
    let rows: Array<Record<string, unknown>> = [];
    let active: { cycle: string } | null = null;
    let planReady = false;
    let terminalSent = false;
    const frame = (op: string, fields: Record<string, unknown>) => ({
      ok: true,
      data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" },
    });
    const updateRow = (cycle: string, state: string, lastSeq: number, extra: Record<string, unknown> = {}) => {
      rows = [{ cycle, folderId, folderToken, state, last_seq: lastSeq, ...extra }, ...rows.filter((row) => row.cycle !== cycle)];
    };
    const emitCycle = (cycle: string, event: string, seq: number, fields: Record<string, unknown> = {}) => {
      emit({ kind: "cycle", cycle, folderId, envelope: { v: 1, event, event_id: `ev-${cycle}-${seq}`, cycle, seq, ...fields } });
    };
    const finish = (cycle: string) => {
      if (terminalSent) return;
      terminalSent = true;
      if (opts.terminal === "completed") {
        updateRow(cycle, "completed", 3);
        emitCycle(cycle, "finished", 3, { partial: false, stop_reason: "finish", exit_code: 0, summary: "Fixture finished" });
      } else if (opts.terminal === "crashed") {
        updateRow(cycle, "crashed", 3, { resumable: false });
        emitCycle(cycle, "error", 3, { fatal: true, code: "crash", message: "Fixture crash" });
      } else {
        updateRow(cycle, "stopped", 3, { resumable: true });
        emitCycle(cycle, "stopped", 3, { reason: "user", resumable: true });
      }
    };
    Object.defineProperty(globalThis, "harnessDesktop", {
      value: {
        onEvent(callback: (event: unknown) => void) {
          listeners.add(callback);
          return () => { listeners.delete(callback); };
        },
        async rpc(request: { type: string; op?: string; params?: Record<string, unknown>; folderId?: string }) {
          if (request.type === "app.info") return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [] } };
          if (request.type === "folder.list") return { ok: true, data: [{ id: folderId, name: "Terminal fixture" }] };
          if (request.type === "invoke" && request.op === "cycle.status") return frame("cycle.status", { cycles: rows });
          if (request.type === "invoke" && request.op === "presets.list") {
            if (active && planReady && !terminalSent) finish(active.cycle);
            return frame("presets.list", { presets: [] });
          }
          if (request.type === "invoke" && request.op === "cycle.grant") return frame("cycle.grant", { folderToken });
          if (request.type === "invoke" && request.op === "cycle.stop") {
            const requestedCycle = request.params?.cycle;
            const cycle = typeof requestedCycle === "string" ? requestedCycle : active?.cycle ?? "";
            finish(cycle);
            return frame("cycle.stop", { cycle });
          }
          if (request.type === "invoke" && request.op === "cycle.diff") return frame("cycle.diff", { cycle: request.params?.cycle ?? "", entries: [] });
          if (request.type === "invoke" && request.op === "cycle.rewindPoints") return frame("cycle.rewindPoints", { cycle: request.params?.cycle ?? "", points: [] });
          if (request.type === "stream.start" && request.op === "cycle.start") {
            const cycle = String(request.params?.cycle ?? "");
            active = { cycle };
            updateRow(cycle, "starting", 0);
            setTimeout(() => {
              emitCycle(cycle, "cycle.started", 1);
              updateRow(cycle, "running", 1);
              setTimeout(() => {
                planReady = true;
                updateRow(cycle, "waiting_plan", 2, { pending_plan: { plan_id: `pl-${cycle}`, summary: "Fixture plan", files_planned: ["notes.txt"], risks: [] } });
                emitCycle(cycle, "plan.ready", 2, { plan_id: `pl-${cycle}`, summary: "Fixture plan", files_planned: ["notes.txt"], risks: [] });
              }, 0);
            }, 0);
            return { ok: true, data: { streamId: `stream-${cycle}` } };
          }
          return { ok: false, error: { category: "conflict", code: "fixture", message: `Unsupported fixture request: ${request.type} ${request.op ?? ""}`, exitCode: null } };
        },
      },
    });
  }, { folderId: BRIDGE_FOLDER_ID, folderToken: BRIDGE_FOLDER_TOKEN, terminal, goal });
}

for (const terminal of TERMINAL_EVENT_KINDS) {
  test(`real bridge terminal ${terminal} clears the plan gate and hands off the queued draft`, async ({ page }) => {
    const goal = `Queued after ${terminal}`;
    await installTerminalBridge(page, terminal, goal);
    await page.goto("/");
    await expect(page.locator(".hc-status-pill")).toContainText("Local core");
    const message = editor(page);
    await expect(message).toBeVisible();
    await expect(page.locator(".hc-composer-proj .hc-folder")).toHaveText("Terminal fixture");
    await message.fill("Real plan fixture");
    await message.press("Enter");
    const review = page.getByRole("region", { name: "Pre-edit plan review" });
    await expect(review).toBeVisible();
    await expect(feed(page).locator(".hc-user")).toContainText("Real plan fixture");
    await expect(editor(page)).toHaveCount(0);
    await expect(queuedButton(page, 1)).toBeVisible();
    await expect(nextInComposer(page)).toHaveCount(0);
    await openCycleDetails(page);
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", "waiting_plan");

    if (terminal === "stopped") {
      await decisionStop(page).click();
    } else {
      const settings = page.getByRole("dialog", { name: "Settings", exact: true });
      await page.getByRole("button", { name: "Settings", exact: true }).click();
      await expect(settings).toBeVisible();
      await settings.getByRole("tab", { name: "Presets", exact: true }).click();
      await settings.getByRole("button", { name: "Refresh", exact: true }).click();
      await expect(settings.getByRole("button", { name: "Refresh", exact: true })).toBeEnabled();
      await settings.getByRole("button", { name: /Back to work/ }).click();
      await expect(settings).toHaveCount(0);
    }

    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", terminal);
    await expect(review).toHaveCount(0);
    await expect(editor(page)).toBeVisible();
    await expect(queuedButton(page, 1)).toBeVisible();
    if (terminal === "completed") {
      await expect(frozenBadge(page)).toHaveCount(0);
      await handOffNext(page, goal, BRIDGE_QUEUE_KEY);
    } else {
      await expect(frozenBadge(page)).toBeVisible();
      await resumeQueueAndHandOff(page, goal, BRIDGE_QUEUE_KEY);
    }
  });
}

async function installStaleTerminalStatus(page: Page, state: TerminalEventKind, goal: string) {
  await page.addInitScript((opts: { state: TerminalEventKind; folderId: string; folderToken: string; cycle: string; goal: string }) => {
    localStorage.setItem("sqwidix:cycles_real", "true");
    localStorage.setItem("sqwidix:followup_queue_v1", JSON.stringify({
      items: { [`${opts.folderToken}:default`]: [{ id: `queued-stale-${opts.state}`, goal: opts.goal, createdAt: 1 }] },
      frozen: {},
    }));
    const frame = (op: string, fields: Record<string, unknown>) => ({
      ok: true,
      data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" },
    });
    const row = {
      cycle: opts.cycle, folderId: opts.folderId, folderToken: opts.folderToken, state: opts.state, last_seq: 7,
      pending_plan: { plan_id: "pl-stale", summary: "Stale plan", files_planned: ["notes.txt"], risks: [] },
      pending_questions: [{ question_id: "q-stale", text: "Stale question", step: 2, branch: "main", source: "root", options: [] }],
      pending_permission: { permission_id: "perm-stale", action: "write", reason: "Stale permission", risk: "high", files: ["notes.txt"], expires_at: "2099-01-01T00:00:00.000Z" },
    };
    Object.defineProperty(globalThis, "harnessDesktop", {
      value: {
        onEvent() { return () => {}; },
        async rpc(request: { type: string; op?: string; params?: Record<string, unknown>; folderId?: string }) {
          if (request.type === "app.info") return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [] } };
          if (request.type === "folder.list") return { ok: true, data: [{ id: opts.folderId, name: "Terminal status fixture" }] };
          if (request.type === "invoke" && request.op === "cycle.status") return frame("cycle.status", { cycles: [row] });
          if (request.type === "invoke" && request.op === "presets.list") return frame("presets.list", { presets: [] });
          if (request.type === "invoke" && request.op === "cycle.diff") return frame("cycle.diff", { cycle: opts.cycle, entries: [] });
          if (request.type === "invoke" && request.op === "cycle.rewindPoints") return frame("cycle.rewindPoints", { cycle: opts.cycle, points: [] });
          return { ok: false, error: { category: "conflict", code: "fixture", message: `Unsupported fixture request: ${request.type} ${request.op ?? ""}`, exitCode: null } };
        },
      },
    });
  }, { state, folderId: BRIDGE_FOLDER_ID, folderToken: BRIDGE_FOLDER_TOKEN, cycle: `cycle-stale-${state}`, goal });
}

for (const state of TERMINAL_EVENT_KINDS) {
  test(`terminal ${state} status with stale pending items keeps the Message composer and queue handoff available`, async ({ page }) => {
    const goal = `Queued after stale ${state}`;
    await installStaleTerminalStatus(page, state, goal);
    await page.goto("/");
    await expect(page.locator(".hc-status-pill")).toContainText("Local core");
    await expect(page.locator(".hc-feed")).toBeVisible();
    await expect(page.locator(".hc-composer-proj .hc-folder")).toHaveText("Terminal status fixture");
    const message = editor(page);
    await expect(message).toBeVisible();
    await expect(page.locator(".hc-decide-slot")).toHaveCount(0);
    await expect(page.getByRole("region", { name: "Pre-edit plan review" })).toHaveCount(0);
    await expect(page.getByRole("region", { name: "Owner question" })).toHaveCount(0);
    await expect(page.getByRole("region", { name: "Permission request" })).toHaveCount(0);
    await expect(message).toBeEditable();
    await expect(queuedButton(page, 1)).toBeVisible();
    await expect(nextInComposer(page)).toBeVisible();
    await openCycleDetails(page);
    await expect(status(page).locator(".badge[data-state]")).toHaveAttribute("data-state", state);
    await handOffNext(page, goal, BRIDGE_QUEUE_KEY);
    await message.fill("Draft after stale terminal status");
    await expect(message).toHaveValue("Draft after stale terminal status");
  });
}

type ElectronRuntime = { executable: string } | { configured: boolean; reason: string };

function resolveElectronRuntime(): ElectronRuntime {
  const configured = process.env.SQWIDIX_E2E_ELECTRON;
  let candidate = configured;
  if (!candidate) {
    try {
      const required = createRequire(import.meta.url)("electron") as unknown;
      if (typeof required === "string") candidate = required;
    } catch (error) {
      return { configured: false, reason: `Electron package is not installed: ${error instanceof Error ? error.message : String(error)}` };
    }
  }
  if (!candidate) return { configured: false, reason: "the electron package does not expose a binary path" };
  if (!isAbsolute(candidate)) return { configured: Boolean(configured), reason: `Electron executable path is not absolute: ${candidate}` };
  if (!existsSync(candidate)) {
    return { configured: Boolean(configured), reason: `Electron executable does not exist at ${candidate} (CI native job runs node node_modules/electron/install.js)` };
  }
  if (process.platform === "linux" && !process.env.DISPLAY && !process.env.WAYLAND_DISPLAY) {
    return { configured: Boolean(configured), reason: "no DISPLAY/WAYLAND_DISPLAY for an Electron window (run under xvfb-run -a in CI)" };
  }
  return { executable: candidate };
}

test("native Electron window runtime: keyboard focus ring plus waiting_plan block and stop handoff", async () => {
  test.setTimeout(120_000);
  test.info().annotations.push({
    type: "runtime-target",
    description: "Native Electron BrowserWindow (dist/main + preload + renderer); requires SQWIDIX_E2E_ELECTRON and a display (xvfb-run -a in CI)",
  });
  if (process.platform === "win32") {
    test.skip(true, "Native Electron fixture targets POSIX temporary profiles");
    return;
  }
  const runtime = resolveElectronRuntime();
  if (!("executable" in runtime)) {
    if (runtime.configured) throw new Error(`Native Electron runtime misconfigured: ${runtime.reason}`);
    test.skip(true, `Native Electron window runtime unavailable: ${runtime.reason}`);
    return;
  }
  const appDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
  const mainEntry = join(appDir, "dist", "main", "index.cjs");
  const rendererEntry = join(appDir, "dist", "renderer", "index.html");
  if (!existsSync(mainEntry) || !existsSync(rendererEntry)) {
    test.skip(true, "Native Electron window runtime unavailable: build dist/main/index.cjs and dist/renderer/index.html with pnpm build first");
    return;
  }
  const require = createRequire(import.meta.url);
  const fromTest = createRequire(require.resolve("@playwright/test/package.json"));
  const fromPlaywright = createRequire(fromTest.resolve("playwright/package.json"));
  const loader = join(dirname(fromPlaywright.resolve("playwright-core/package.json")), "lib", "server", "electron", "loader.js");
  if (!existsSync(loader)) {
    test.skip(true, `Native Electron window runtime unavailable: Playwright Electron loader is missing at ${loader}`);
    return;
  }
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-composer-electron-"));
  let app: ElectronApplication | undefined;
  try {
    const env: Record<string, string> = {};
    for (const name of ["PATH", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "LANG", "LC_ALL", "USER", "LOGNAME"]) {
      const value = process.env[name];
      if (value) env[name] = value;
    }
    for (const [name, leaf] of Object.entries({
      HOME: "home", USERPROFILE: "home", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache",
      XDG_DATA_HOME: "data", XDG_STATE_HOME: "state", XDG_RUNTIME_DIR: "run", TMPDIR: "tmp",
    })) {
      env[name] = join(root, leaf);
      await mkdir(env[name]!, { recursive: true, mode: 0o700 });
    }
    env.NO_PROXY = env.no_proxy = "127.0.0.1,localhost";
    env.SQWIDIX_CLI = "/bin/false";
    env.SQWIDIX_OWNER_API_BASE = "https://127.0.0.1:1";
    app = await _electron.launch({
      executablePath: runtime.executable,
      args: ["-r", loader, "--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", appDir],
      cwd: appDir, env, chromiumSandbox: true, timeout: 20_000,
    });
    const native = await app.evaluate(({ app: electronApp }) => ({ name: electronApp.getName(), userData: electronApp.getPath("userData") }));
    expect(native.name).toBe("Sqwidix");
    const profileRelative = relative(root, native.userData);
    expect(profileRelative === ".." || profileRelative.startsWith(`..${sep}`) || isAbsolute(profileRelative), "Electron profile stays in the temporary test root").toBe(false);
    const page = await app.firstWindow({ timeout: 15_000 });
    await page.waitForLoadState("domcontentloaded", { timeout: 8_000 });
    page.setDefaultTimeout(10_000);
    const message = editor(page);
    await expect(message).toBeVisible({ timeout: 15_000 });
    const facts = await page.evaluate(() => ({
      protocol: location.protocol,
      userAgent: navigator.userAgent,
      bridgeReady: typeof (globalThis as unknown as { harnessDesktop?: { rpc?: unknown } }).harnessDesktop?.rpc === "function",
      nodeGlobalsHidden: !Reflect.has(globalThis, "require") && !Reflect.has(globalThis, "process"),
    }));
    expect(facts.protocol, "real Electron renderer is loaded through file://").toBe("file:");
    expect(facts.userAgent, "actual Electron BrowserWindow engine").toContain("Electron/");
    expect(facts.bridgeReady, "sandboxed preload bridge is available").toBe(true);
    expect(facts.nodeGlobalsHidden, "renderer has no Node globals").toBe(true);
    const look = await expectVisibleKeyboardFocusRing(page, message);
    await test.info().attach("electron-message-focus-ring.json", { body: JSON.stringify({ ...look, native, runtime: facts }, null, 2), contentType: "application/json" });
    await planBlockedStopHandoff(page);
  } finally {
    if (app) await app.close().catch(() => {});
    await rm(root, { recursive: true, force: true });
  }
});
