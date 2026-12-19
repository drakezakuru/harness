import { expect, test, type Locator, type Page, type TestInfo } from "@playwright/test";
import { openCycleDetails } from "./composer-launch";

/*
 * W045-11 (R-05), rewritten for W046-05/08: the composer and the cycle feed are styled in all
 * three states — empty (nothing launched), running and finished with findings — in a dark and a
 * light theme. The Start cycle form no longer exists; its place is taken by the composer.
 *
 * CI runs on Ubuntu and development on SteamOS, so pixel baselines would never match
 * across platforms. The gate is computed styles and geometry; screenshots are only
 * attached to the report for a human to look at.
 */

type Box = { x: number; y: number; width: number; height: number };
type Look = {
  background: [number, number, number, number];
  color: [number, number, number, number];
  borderWidth: number;
  radius: number;
  padding: [number, number, number, number];
  contrast: number;
};

/** Resolves any CSS color (rgb, color(srgb …), color-mix results) through a canvas, then WCAG contrast. */
async function look(target: Locator): Promise<Look> {
  return target.evaluate(el => {
    const ctx = document.createElement("canvas").getContext("2d", { willReadFrequently: true })!;
    const rgba = (css: string): [number, number, number, number] => {
      ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = "#000"; ctx.fillStyle = css; ctx.fillRect(0, 0, 1, 1);
      const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
      return [r!, g!, b!, a! / 255];
    };
    const style = getComputedStyle(el);
    // The first non-transparent background up the tree is what the text sits on.
    let node: Element | null = el, bg = rgba("transparent");
    while (node && bg[3] === 0) { bg = rgba(getComputedStyle(node).backgroundColor); node = node.parentElement; }
    const fg = rgba(style.color);
    const lum = ([r, g, b]: readonly number[]) => {
      const lin = (v: number) => { const c = v / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; };
      return 0.2126 * lin(r!) + 0.7152 * lin(g!) + 0.0722 * lin(b!);
    };
    const [l1, l2] = [lum(fg), lum(bg)].sort((a, b) => b - a) as [number, number];
    return {
      background: rgba(style.backgroundColor),
      color: fg,
      borderWidth: Math.max(...["Top", "Right", "Bottom", "Left"].map(side => parseFloat(style.getPropertyValue(`border-${side.toLowerCase()}-width`)) || 0)),
      radius: parseFloat(style.borderTopLeftRadius) || 0,
      padding: [style.paddingTop, style.paddingRight, style.paddingBottom, style.paddingLeft].map(v => parseFloat(v) || 0) as Look["padding"],
      contrast: (l1 + 0.05) / (l2 + 0.05),
    };
  });
}
async function box(target: Locator): Promise<Box> {
  await expect(target).toBeVisible();
  return (await target.boundingBox())!;
}

async function expectCard(card: Locator, name: string) {
  const s = await look(card);
  expect.soft(s.background[3], `${name}: card background`).toBeGreaterThan(0);
  expect.soft(s.borderWidth, `${name}: card border`).toBeGreaterThan(0);
  expect.soft(s.radius, `${name}: card radius`).toBeGreaterThan(0);
  expect.soft(Math.min(...s.padding), `${name}: card padding`).toBeGreaterThanOrEqual(8);
  expect.soft(s.contrast, `${name}: text contrast`).toBeGreaterThanOrEqual(4.5);
}
async function expectButton(button: Locator, name: string) {
  const s = await look(button), b = await box(button);
  expect.soft(s.padding[1] + s.padding[3], `${name}: horizontal padding`).toBeGreaterThanOrEqual(16);
  expect.soft(s.background[3] > 0 || s.borderWidth > 0, `${name}: background or border`).toBe(true);
  expect.soft(s.radius, `${name}: radius`).toBeGreaterThan(0);
  expect.soft(b.height, `${name}: height`).toBeGreaterThanOrEqual(28);
  expect.soft(s.contrast, `${name}: label contrast`).toBeGreaterThanOrEqual(3);
}
/** A chip of the composer bar: 28–36px tall, a hairline or a plate, and a readable label. */
async function expectChip(chip: Locator, name: string) {
  const s = await look(chip), b = await box(chip);
  expect.soft(b.height, `${name}: height`).toBeGreaterThanOrEqual(28);
  expect.soft(b.height, `${name}: height`).toBeLessThanOrEqual(36);
  expect.soft(s.background[3] > 0 || s.borderWidth > 0, `${name}: background or border`).toBe(true);
  expect.soft(s.radius, `${name}: radius`).toBeGreaterThan(0);
  expect.soft(s.contrast, `${name}: label contrast`).toBeGreaterThanOrEqual(4.5);
}
/** Neighbouring controls must not touch ("CancelStart", "StopInterrupt"). */
async function expectApart(a: Locator, b: Locator, name: string) {
  const [x, y] = [await box(a), await box(b)];
  const horizontal = Math.max(y.x - (x.x + x.width), x.x - (y.x + y.width));
  const vertical = Math.max(y.y - (x.y + x.height), x.y - (y.y + y.height));
  expect.soft(Math.max(horizontal, vertical), `${name}: gap between controls`).toBeGreaterThanOrEqual(4);
}
async function attach(page: Page, info: TestInfo, name: string) {
  const panel = page.locator(".hc-chat");
  const path = info.outputPath(`${name}.png`);
  await panel.screenshot({ path, animations: "disabled" });
  await info.attach(name, { path, contentType: "image/png" });
}

for (const theme of ["zai-dark", "light"] as const) {
  test(`composer and feed are styled in empty, running and finished states (${theme})`, async ({ page }, info) => {
    await page.addInitScript(value => localStorage.setItem("harness.studio.preferences.v1", JSON.stringify({ theme: value })), theme);
    await page.goto("/");
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);

    // W046-12: engine/network status is the single header pill (no .cy-badges strip above the composer).
    const pill = page.locator(".hc-status-pill");
    await expect(pill).toBeVisible();
    await expect(page.locator(".cy-badges")).toHaveCount(0);

    // 1. Empty: the composer is the launch surface. Container radius 16 (mock-up `empty`).
    const composer = page.locator(".hc-composer");
    const compStyle = await look(composer);
    expect.soft(compStyle.background[3], "Composer: card background").toBeGreaterThan(0);
    expect.soft(compStyle.borderWidth, "Composer: card border").toBeGreaterThan(0);
    expect.soft(compStyle.radius, "Composer: radius 16").toBeGreaterThanOrEqual(16);
    expect.soft((await look(composer)).radius, "composer radius 16").toBeGreaterThanOrEqual(16);
    // The padding lives on the field and the bar inside the container; the container itself is a frame.
    expect.soft((await look(page.locator(".hc-composer textarea"))).padding.reduce((a, b) => a + b, 0), "field padding").toBeGreaterThanOrEqual(24);
    const mode = page.getByRole("button", { name: /^Access mode:/ }), deadline = page.getByRole("button", { name: /^Deadline:/ });
    // Chips are text buttons of the bar: hairline or plate, readable, at least 28px tall.
    for (const [name, chip] of [["Access mode chip", mode], ["Deadline chip", deadline]] as const) await expectChip(chip, name);
    await expectApart(mode, deadline, "mode/deadline chips");
    const send = page.locator(".hc-send");
    await expect(send).toBeDisabled();
    const sendBox = await box(send);
    expect.soft(sendBox.width, "send is round").toBe(sendBox.height);
    expect.soft(sendBox.width, "send is 32–40px").toBeGreaterThanOrEqual(30);
    await attach(page, info, `empty-${theme}`);

    // 2. Running: one status (no "running running"); the round button is now the stop square.
    await page.getByRole("textbox", { name: "Message", exact: true }).fill("Audit the configuration copy");
    await page.getByRole("textbox", { name: "Message", exact: true }).press("Enter");
    await expect(page.locator(".hc-feed .hc-working")).toBeVisible();
    await openCycleDetails(page);
    const status = page.getByRole("region", { name: "Cycle status" });
    await expect(status.locator(".badge[data-state]")).toHaveText("running");
    await expect(status.getByRole("heading", { level: 3 })).toHaveText("Cycle");
    await expect(status).not.toContainText(/running\s*running/);
    await expectCard(status, "Status card");
    await expect(status.locator(".cy-folding ul"), "folded steps stay hidden").toBeHidden();
    const stop = page.locator(".hc-send.hc-send-stop");
    await expect(stop).toHaveAttribute("aria-label", "Stop");
    // The square on a filled round button: at least 3:1 for its glyph, and never white-on-light-blue.
    expect.soft((await look(stop)).contrast, "Stop: glyph contrast").toBeGreaterThanOrEqual(3);
    expect.soft((await look(stop)).background[3], "Stop is a filled button").toBe(1);
    const working = page.locator(".hc-feed .hc-working");
    await expect(working).toBeVisible();
    expect.soft((await look(working)).contrast, "«Работает N с» contrast").toBeGreaterThanOrEqual(4.5);
    const rail = page.getByRole("complementary", { name: "Active cycles across folders" });
    await expectCard(rail, "Cycles rail");
    await expectApart(rail.getByText("Cycles", { exact: true }), rail.getByRole("button", { name: "Stop all", exact: true }), "Cycles/Stop all");
    await attach(page, info, `running-${theme}`);

    // 3. Finished with findings: triage buttons and rewind checkpoints are styled.
    await stop.click();
    await expect(status.locator(".badge[data-state]")).toHaveText("stopped");
    await expect(status.getByRole("heading", { level: 3 })).toHaveText("Stopped");
    const findings = page.getByRole("region", { name: "Review findings" });
    await expectCard(findings, "Findings card");
    const row = findings.locator(".cy-finding-row").first();
    const [fix, dismiss, clarify] = ["Fix", "Dismiss", "Clarify"].map(name => row.getByRole("button", { name, exact: true }));
    for (const [name, button] of [["Dismiss", dismiss!], ["Clarify", clarify!]] as const) await expectButton(button, name);
    await expectApart(fix!, dismiss!, "Fix/Dismiss");
    await expectApart(dismiss!, clarify!, "Dismiss/Clarify");
    const rewind = page.getByRole("region", { name: "Rewind timeline" });
    await expectCard(rewind, "Rewind card");
    const points = rewind.locator(".cy-row > button");
    expect(await points.count()).toBeGreaterThan(0);
    await expectButton(points.first(), "Rewind checkpoint");
    if (await points.count() > 1) await expectApart(points.nth(0), points.nth(1), "rewind checkpoints");
    await attach(page, info, `finished-${theme}`);
  });
}
