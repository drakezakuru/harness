import { expect, test, type Locator, type Page, type TestInfo } from "@playwright/test";

/*
 * W045-11 (R-05): the cycle panel is styled in all three states — Start, running and
 * finished with findings — in a dark and a light theme.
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
/** Neighbouring controls must not touch ("CancelStart", "StopInterrupt"). */
async function expectApart(a: Locator, b: Locator, name: string) {
  const [x, y] = [await box(a), await box(b)];
  const horizontal = Math.max(y.x - (x.x + x.width), x.x - (y.x + y.width));
  const vertical = Math.max(y.y - (x.y + x.height), x.y - (y.y + y.height));
  expect.soft(Math.max(horizontal, vertical), `${name}: gap between controls`).toBeGreaterThanOrEqual(4);
}
/** A caption sits above its field with a gap, never glued on the same line. */
async function expectStacked(label: Locator, field: Locator, name: string) {
  const [l, f] = [await box(label), await box(field)];
  expect.soft(f.y - (l.y + l.height), `${name}: caption above the field`).toBeGreaterThanOrEqual(2);
}
async function attach(page: Page, info: TestInfo, name: string) {
  const panel = page.locator(".cy-panel");
  const path = info.outputPath(`${name}.png`);
  await panel.screenshot({ path, animations: "disabled" });
  await info.attach(name, { path, contentType: "image/png" });
}

for (const theme of ["zai-dark", "light"] as const) {
  test(`cycle panel is styled in Start, running and finished states (${theme})`, async ({ page }, info) => {
    await page.addInitScript(value => localStorage.setItem("harness.studio.preferences.v1", JSON.stringify({ theme: value })), theme);
    await page.goto("/");
    await expect(page.locator("html")).toHaveAttribute("data-theme", theme);

    // Chips: "Fake core" and "Network: denied" are separate pills, not glued text.
    const chips = page.locator(".cy-badges .badge");
    await expect(chips).toHaveCount(2);
    await expectApart(chips.nth(0), chips.nth(1), "engine/network chips");
    expect.soft((await look(chips.nth(0))).borderWidth, "chip border").toBeGreaterThan(0);

    // 1. Start: Send with a task opens the launch form.
    await page.getByRole("textbox", { name: "Message", exact: true }).fill("Audit the configuration copy");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    const start = page.getByRole("region", { name: "Cycle launch configuration" });
    await expect(start.getByLabel("Goal")).toHaveValue("Audit the configuration copy");
    await expectCard(start, "Start card");
    const cancel = start.getByRole("button", { name: "Cancel", exact: true });
    const launch = start.getByRole("button", { name: "Start", exact: true });
    await expectButton(cancel, "Cancel");
    await expectButton(launch, "Start");
    await expectApart(cancel, launch, "Cancel/Start");
    const primary = await look(launch);
    expect.soft(primary.background[3], "Start is a filled primary button").toBe(1);
    await expectStacked(start.locator("label[for=cy-preset]"), start.locator("#cy-preset"), "Preset");
    await expectStacked(start.locator("label[for=cy-goal]"), start.locator("#cy-goal"), "Goal");
    for (const [caption, field] of [["Permission mode", "Cycle permission mode"], ["Deadline", "Deadline mode"]] as const) {
      await expectStacked(start.getByText(caption, { exact: true }), start.getByLabel(field, { exact: true }), caption);
    }
    const plan = start.getByRole("checkbox", { name: "Plan before edit (read-only first)" });
    // The caption is a bare text node next to the checkbox: measure it with a Range.
    const checkGap = await plan.evaluate(input => {
      const text = [...input.parentElement!.childNodes].find(n => n.nodeType === Node.TEXT_NODE && n.textContent!.trim().length > 1)!;
      const range = document.createRange(); range.selectNodeContents(text);
      const r = [...range.getClientRects()].find(rect => rect.width > 4)!;
      return r.left - input.getBoundingClientRect().right;
    });
    expect.soft(checkGap, "checkbox/caption gap").toBeGreaterThanOrEqual(4);
    await expectApart(start.getByText("Plan before edit (read-only first)", { exact: true }), start.getByText("Deadline", { exact: true }), "checkbox caption/Deadline");
    await attach(page, info, `start-${theme}`);

    // 2. Running: one status (no "running running"), Stop and Interrupt are separate buttons.
    await launch.click();
    const status = page.getByRole("region", { name: "Cycle status" });
    await expect(status.locator(".badge[data-state]")).toHaveText("running");
    await expect(status.getByRole("heading", { level: 3 })).toHaveText("Cycle");
    await expect(status).not.toContainText(/running\s*running/);
    await expectCard(status, "Status card");
    await expect(status.locator(".cy-folding ul"), "folded steps stay hidden").toBeHidden();
    const stop = status.getByRole("button", { name: "Stop", exact: true });
    const interrupt = status.getByRole("button", { name: "Interrupt", exact: true });
    await expectButton(stop, "Stop");
    await expectButton(interrupt, "Interrupt");
    await expectApart(stop, interrupt, "Stop/Interrupt");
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
