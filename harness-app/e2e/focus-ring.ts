import { expect, type Locator, type Page } from "@playwright/test";

export type Rgba = [number, number, number, number];
export type FocusRingLook = {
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
export type FocusRingEvidence = {
  unfocused: FocusRingLook;
  focused: FocusRingLook;
  blurred: FocusRingLook;
  restored: FocusRingLook;
};

/** Computes the focus ring against the composited background directly behind it. */
export async function focusRing(target: Locator): Promise<FocusRingLook> {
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

/** Real renderer Tab navigation plus computed :focus-visible ring, token, opacity and contrast evidence. */
export async function expectVisibleKeyboardFocusRing(page: Page, message: Locator): Promise<FocusRingEvidence> {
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
  expect(focused.outlineWidth, "outline uses the designed 2px focus ring").toBe(2);
  expect(focused.outlineColor, "outline color").not.toBe("none");
  expect(focused.outlineAlpha, "outline color is opaque RGBA").toBe(1);
  expect(focused.tokenAlpha, "focus-ring token is opaque").toBe(1);
  expect(focused.usesFocusRingToken, "outline uses the existing --focus-ring token").toBe(true);
  expect(focused.background[3], "effective backdrop is opaque").toBe(1);
  expect(focused.contrast, "focus ring contrast against effective backdrop >= 3").toBeGreaterThanOrEqual(3);
  // Do not compare outlineWidth numerically: an unfocused UA outline can report medium (3px)
  // while the design system explicitly renders the focused 2px solid --focus-ring outline.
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
  expect(restored.outlineStyle, "restored outline style").toBe("solid");
  expect(restored.outlineWidth, "Tab restores the designed 2px outline").toBe(2);
  expect(restored.outlineAlpha, "restored outline color is opaque RGBA").toBe(1);
  expect(restored.tokenAlpha, "restored focus-ring token is opaque").toBe(1);
  expect(restored.usesFocusRingToken, "restored outline still uses --focus-ring").toBe(true);
  expect(restored.background[3], "restored effective backdrop is opaque").toBe(1);
  expect(restored.contrast, "restored contrast against effective backdrop").toBeGreaterThanOrEqual(3);
  return { unfocused, focused, blurred, restored };
}
