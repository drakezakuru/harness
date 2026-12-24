import { expect, test as base, type Locator, type Page } from "@playwright/test";
import { restoreShift, type QualityShift } from "../src/renderer/quality/shift";
import { saveNote } from "./composer-note";

const KEY = "harness.studio.quality-session.v1";
const GOAL = "Проверить интерфейс";
const COMMAND = `работай 3 часа: ${GOAL}`;
const MIN = 60_000;
const TICK = 5 * MIN;
const NOON = Date.UTC(2026, 10, 30, 12);
const iso = (ms: number) => new Date(ms).toISOString();

const test = base.extend({
  page: async ({ page, context, baseURL }, use) => {
    const problems: string[] = [];
    const origin = new URL(baseURL!).origin;
    const observe = (p: Page) => {
      p.on("pageerror", e => problems.push(e.message));
      p.on("console", msg => { if (msg.type() === "error") problems.push(msg.text()); });
      p.on("filechooser", () => problems.push("Unexpected file chooser"));
      p.on("download", () => problems.push("Unexpected download"));
    };
    observe(page);
    context.on("page", observe);
    await context.route("**/*", async route => {
      const req = route.request(), url = new URL(req.url());
      if (req.method() === "GET" && url.origin === origin && (url.pathname === "/" || url.pathname.startsWith("/assets/"))) {
        return route.continue();
      }
      problems.push(`Unexpected ${req.method()} ${url.origin}${url.pathname}`);
      await route.abort("blockedbyclient");
    });
    await context.routeWebSocket("**/*", socket => { problems.push("Unexpected WebSocket"); socket.close(); });
    // Exercise the real desktop-aware renderer, but give it no native capabilities.
    // Only the two read-only boot probes, once per document, can get an in-memory reply.
    await context.addInitScript(() => {
      const boot = new Set(["app.info", "folder.list"]);
      Object.defineProperty(window, "harnessDesktop", { value: {
        rpc: async ({ type, op }: { type: string; op?: string }) => {
          if (boot.delete(type)) return { ok: true, data: type === "folder.list" ? [] : { platform: "test", operations: [] } };
          if (type === "invoke" && op === "presets.list") return { ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: "presets.list", presets: [] }], text: "" } };
          console.error(`Unexpected desktop RPC: ${type}`); // Catch even calls swallowed by the renderer.
          throw new Error("No native IPC, agents or workspace writes in local QA");
        },
        onEvent: () => { console.error("Unexpected desktop event subscription"); return () => {}; },
      } });
    });
    await page.clock.install({ time: new Date(NOON - MIN) });
    await page.clock.pauseAt(new Date(NOON));
    await page.goto("/");
    await use(page);
    expect(problems, "Only local static assets and boot metadata are allowed").toEqual([]);
  },
});

const region = (page: Page, name: string) => page.getByRole("region", { name, exact: true });
const button = (scope: Locator | Page, name: string) => scope.getByRole("button", { name, exact: true });
const chat = (page: Page) => region(page, "Task"); // W046-12: the conversation region follows the mock-up's «Задача»
const proposal = (page: Page) => chat(page).getByRole("region", { name: "Start a local QA shift?", exact: true });
const shift = (page: Page) => region(page, "Local QA shift");
const editor = (page: Page, name = "Message") => page.getByRole("textbox", { name, exact: true });
async function send(page: Page, text: string, field = "Message") {
  const input = editor(page, field);
  await input.fill(text);
  await input.press("Enter");
}
const stored = (page: Page) => page.evaluate(key => sessionStorage.getItem(key), KEY);
async function checkpoint(page: Page): Promise<QualityShift> {
  const raw = await stored(page);
  if (!raw) throw new Error("Expected a local QA checkpoint in this tab's sessionStorage");
  return JSON.parse(raw);
}
const diagnosticRecord = (value: unknown): Record<string, unknown> | null =>
  typeof value === "object" && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : null;
const diagnosticInteger = (value: unknown): number | null =>
  typeof value === "number" && Number.isFinite(value) && Number.isInteger(value) ? value : null;
async function activeResumeDiagnostic(page: Page, beforeUnload: QualityShift) {
  const sample = await page.evaluate(key => {
    let storageRead: "ok" | "unreadable" = "ok", raw: string | null = null, length: number | null = null;
    try {
      const value = sessionStorage.getItem(key);
      length = value?.length ?? null;
      raw = value !== null && value.length <= 32_000 ? value : null;
    } catch {
      storageRead = "unreadable";
    }
    const canvas = document.querySelector("main.st-canvas");
    const toggles = [...document.querySelectorAll<HTMLButtonElement>(".hc-chat section.qs-card button.qs-toggle")];
    const toggle = toggles[0] ?? null;
    const state = toggle?.querySelector(".qs-state")?.textContent;
    const stops = [...document.querySelectorAll<HTMLButtonElement>(".hc-chat section.qs-card button.qs-stop")];
    const stop = stops[0] ?? null;
    const style = stop ? getComputedStyle(stop) : null;
    const display = style?.display ?? null;
    const visibility = style?.visibility ?? null;
    const rect = stop?.getBoundingClientRect() ?? null;
    const finite = (value: number) => Number.isFinite(value) ? value : null;
    const language = document.documentElement.lang.trim().toLowerCase();
    const displays = new Set(["none", "inline", "inline-block", "block", "flex", "inline-flex", "grid", "inline-grid", "contents"]);
    return {
      storage: { read: storageRead, raw, length },
      visibilityState: document.visibilityState,
      documentLanguage: !language ? null : language === "en" || language.startsWith("en-") ? "en" : language === "ru" || language.startsWith("ru-") ? "ru" : "other",
      canvasCount: document.querySelectorAll("main.st-canvas").length,
      canvasInert: canvas ? canvas.hasAttribute("inert") : null,
      chatCount: document.querySelectorAll(".hc-chat").length,
      composerCount: document.querySelectorAll(".hc-chat .hc-composer").length,
      qaCardCount: document.querySelectorAll(".hc-chat section.qs-card").length,
      qaRegionCount: document.querySelectorAll('.hc-chat section.qs-card[aria-label="Local QA shift"]').length,
      qaToggleCount: toggles.length,
      toggleState: !toggle ? null : state === "Active" || state === "Идёт" ? "active" : state === "Stopped" || state === "Остановлена" ? "stopped" : state === "Completed" || state === "Завершена" ? "completed" : "unknown",
      stopCount: stops.length,
      stopHasExactEnglishName: stop?.getAttribute("aria-label") === "Stop local QA",
      stopDisplay: display === null ? null : displays.has(display) ? display : "other",
      stopVisibility: visibility === "visible" || visibility === "hidden" || visibility === "collapse" ? visibility : visibility === null ? null : "other",
      stopBox: rect ? { x: finite(rect.x), y: finite(rect.y), width: finite(rect.width), height: finite(rect.height) } : null,
    };
  }, KEY);

  let checkpointReadState: "unreadable" | "missing" | "invalid-json" | "oversize" | "rejected" | "readable" =
    sample.storage.read === "unreadable" ? "unreadable" : sample.storage.length === null ? "missing" : sample.storage.length > 32_000 ? "oversize" : "rejected";
  let restored: QualityShift | null = null, parsed: Record<string, unknown> | null = null;
  if (sample.storage.read === "ok" && sample.storage.raw !== null && sample.storage.length !== null && sample.storage.length <= 32_000) {
    try {
      const value: unknown = JSON.parse(sample.storage.raw);
      parsed = diagnosticRecord(value);
      try {
        // Probe the production decoder at the return time without writing or advancing the browser clock.
        restored = restoreShift(value, NOON + 51 * MIN);
        if (restored) checkpointReadState = "readable";
      } catch {
        restored = null;
        checkpointReadState = "rejected";
      }
    } catch {
      checkpointReadState = "invalid-json";
    }
  }
  const rawStatus = parsed?.status;
  const rawPasses = diagnosticInteger(parsed?.passes);
  const rawLastPassAt = diagnosticInteger(parsed?.lastPassAt);
  const rawHistory: unknown = parsed?.history;
  const history = Array.isArray(rawHistory) ? rawHistory : null;
  const historyPrefixMatches = history ? history.length >= beforeUnload.history.length &&
    beforeUnload.history.every((entry, index) => JSON.stringify(history[index]) === JSON.stringify(entry)) : null;
  const expectedThirdPassAt = NOON + 51 * MIN;
  return {
    checkpointReadState,
    restoredStatus: restored?.status ?? null,
    restoredVersionMatches: restored ? restored.version === 2 : null,
    restoredObjectiveMatches: restored ? restored.objective === GOAL : null,
    restoredStartedAtMatches: restored ? restored.startedAt === NOON : null,
    restoredDeadlineMatches: restored ? restored.deadline === NOON + 180 * MIN : null,
    rawEqualsBeforeUnload: sample.storage.raw === null ? null : sample.storage.raw === JSON.stringify(beforeUnload),
    rawStatus: rawStatus === "active" || rawStatus === "stopped" || rawStatus === "completed" ? rawStatus : parsed ? "unknown" : null,
    rawPasses,
    rawUpdatedAt: diagnosticInteger(parsed?.updatedAt),
    rawLastPassAt,
    historyTimestamps: history?.slice(0, 8).map(entry => diagnosticInteger(diagnosticRecord(entry)?.at)) ?? null,
    historyPrefixMatches,
    rawHasExpectedThirdPass: parsed ? rawPasses === 3 && rawLastPassAt === expectedThirdPassAt && history?.length === 3 &&
      diagnosticInteger(diagnosticRecord(history[2])?.at) === expectedThirdPassAt && historyPrefixMatches === true : null,
    expectedPassCount: 3,
    restoredPasses: restored?.passes ?? null,
    restoredUpdatedAt: restored?.updatedAt ?? null,
    restoredLastPassAt: restored?.lastPassAt ?? null,
    visibilityState: sample.visibilityState,
    documentLanguage: sample.documentLanguage,
    canvasCount: sample.canvasCount,
    canvasInert: sample.canvasInert,
    chatCount: sample.chatCount,
    composerCount: sample.composerCount,
    qaCardCount: sample.qaCardCount,
    qaRegionCount: sample.qaRegionCount,
    qaToggleCount: sample.qaToggleCount,
    toggleState: sample.toggleState,
    stopCount: sample.stopCount,
    stopHasExactEnglishName: sample.stopHasExactEnglishName,
    stopDisplay: sample.stopDisplay,
    stopVisibility: sample.stopVisibility,
    stopBox: sample.stopBox,
  };
}
async function start(page: Page) {
  await send(page, COMMAND);
  await button(proposal(page), "Start local QA").click();
  await expect(button(shift(page), "Stop local QA")).toBeVisible();
}
async function inlineAboveComposer(card: Locator, field: Locator) {
  const [box, input] = await Promise.all([card.boundingBox(), field.boundingBox()]);
  expect(box).not.toBeNull();
  expect(input).not.toBeNull();
  expect(box!.y + box!.height, "QA must not cover the composer").toBeLessThanOrEqual(input!.y);
  expect(Math.min(box!.x + box!.width, input!.x + input!.width)).toBeGreaterThan(Math.max(box!.x, input!.x));
}

test("the composer asks before starting; the fixed local review survives RU, reload and Stop", async ({ page }, info) => {
  const history = page.getByRole("log");
  await saveNote(page, "A normal local chat note");
  await page.clock.runFor(2_000);
  await expect(history).toContainText("No agent was started.");
  // Count actual message rows; lazy Markdown may commit after the local reply is already visible.
  const rows = history.locator(":scope > *");
  await expect(rows).toHaveCount(3);
  const preferences = await page.evaluate(() => ({ ...localStorage }));

  await send(page, COMMAND);
  const offer = proposal(page), field = editor(page);
  await expect(offer.getByRole("textbox", { name: "Objective" })).toHaveValue(GOAL);
  await expect(offer.getByRole("spinbutton", { name: "Duration (min)" })).toHaveValue("180");
  await expect(field).toHaveValue("");
  await inlineAboveComposer(offer, field);
  await expect(offer.locator("time")).toHaveAttribute("datetime", iso(NOON + 2_000 + 180 * MIN));
  await offer.getByRole("textbox", { name: "Objective" }).press("Enter");
  await page.clock.runFor(6 * MIN); // A whole audit interval before consent must do nothing.
  await expect(button(offer, "Start local QA")).toBeVisible();
  await expect(shift(page)).toHaveCount(0);
  expect(await stored(page)).toBeNull();
  await expect(rows).toHaveCount(3);
  await expect(history).not.toContainText(COMMAND); // Neither a user post, assistant reply nor activity.

  await button(offer, "Start local QA").click();
  const card = chat(page).getByRole("region", { name: "Local QA shift", exact: true });
  await expect(button(card, "Stop local QA")).toBeInViewport();
  await inlineAboveComposer(card, field);
  const first = await checkpoint(page), startedAt = NOON + 2_000 + 6 * MIN;
  const deadline = startedAt + 180 * MIN;
  expect(first).toMatchObject({ status: "active", objective: GOAL, startedAt, deadline, passes: 1, lastPassAt: startedAt });
  expect(first.history[0]?.observations).toEqual([
    { id: "language", status: "pass", detail: "en" },
    { id: "labels", status: "pass", detail: expect.stringMatching(/^named:[1-9]\d*\/[1-9]\d*$/) },
    { id: "layout", status: "pass", detail: "width:1280/1280" },
  ]);
  const ratio = first.byCheck.labels!.detail.slice("named:".length);
  expect(ratio.split("/")[0]).toBe(ratio.split("/")[1]);
  await expect(rows).toHaveCount(3);
  await expect(history).not.toContainText(COMMAND);
  await expect(button(chat(page), "Active 0")).toBeVisible();

  // A second command may reveal the existing review, never overwrite or clear it.
  await send(page, "work 1 hour: A different objective");
  await expect(proposal(page)).toHaveCount(0);
  await expect(button(card, "Clear local checkpoint")).toHaveCount(0);
  await expect(card.getByText("Check runs: 1", { exact: true })).toBeVisible();
  await expect(card.getByText(`Visible buttons with names: ${ratio}.`, { exact: true })).toBeVisible();
  await expect(card.locator(`time[datetime="${iso(deadline)}"]`)).toBeVisible();
  expect(await checkpoint(page)).toEqual(first);
  await expect(rows).toHaveCount(3);
  await expect(history).not.toContainText(COMMAND);
  await button(page, "Settings").click();
  const settings = page.getByRole("dialog", { name: "Settings" });
  const loading = page.getByRole("status").filter({ hasText: "Loading settings…" });
  await expect(settings.or(loading).first()).toBeVisible();
  // Let the lazy dialog's Suspense reveal timer run while keeping the clock below
  // the next 1s QA check. The same advance is deducted from the next audit tick.
  const settingsRevealMs = 500;
  await page.clock.runFor(settingsRevealMs);
  await expect(settings).toBeVisible();
  await settings.getByRole("tab", { name: "Appearance" }).click();
  await settings.getByRole("combobox", { name: "Interface language" }).selectOption("ru");
  await page.getByRole("button", { name: /Назад к работе/ }).click();
  const ru = region(page, "Локальная проверка");
  await expect(ru.getByText(GOAL, { exact: true })).toBeVisible();
  await expect(ru.getByText("Язык документа: en.", { exact: true })).toBeVisible();
  await expect(ru.getByText(`Видимые кнопки с названием: ${ratio}.`, { exact: true })).toBeVisible();
  await expect(ru.getByText("Страница: 1280 пкс · область просмотра: 1280 пкс.", { exact: true })).toBeVisible();
  expect(await checkpoint(page)).toEqual(first); // Localization is presentation, not a new measurement.
  await page.clock.runFor(TICK - settingsRevealMs);
  await expect(ru.getByText("Язык документа: ru.", { exact: true })).toBeVisible();
  const second = await checkpoint(page);
  expect(second).toMatchObject({ status: "active", startedAt, deadline, objective: GOAL, passes: 2, lastPassAt: startedAt + TICK });
  expect(second.history[0]).toEqual(first.history[0]);
  await page.screenshot({ path: info.outputPath("local-qa-ru.png"), animations: "disabled" });

  await page.reload(); // A new renderer of the same tab, not a seeded checkpoint.
  expect(await checkpoint(page)).toEqual(second);
  await page.waitForLoadState("domcontentloaded");
  await page.clock.runFor(100);
  await expect(ru).toBeVisible();
  await expect(button(ru, "Остановить локальную проверку")).toBeVisible();
  expect(await checkpoint(page)).toEqual(second);
  await saveNote(page, "Обычная заметка во время проверки");
  await page.clock.runFor(2_000);
  await expect(history).toContainText("Обычная заметка во время проверки");
  await expect(history).toContainText("Агент не запускался.");
  await expect(history).not.toContainText(COMMAND);
  expect(await checkpoint(page)).toEqual({ ...second, updatedAt: second.updatedAt + 2_000 }); // Clock only; no extra audit.
  await button(ru, "Остановить локальную проверку").click();
  const stopped = await checkpoint(page);
  expect(stopped).toMatchObject({ status: "stopped", startedAt, deadline, passes: 2, history: second.history });
  await page.reload();
  await page.clock.runFor(181 * MIN);
  await expect(button(ru, "Локальная проверка Остановлена")).toBeVisible();
  await expect(button(ru, "Остановить локальную проверку")).toHaveCount(0);
  expect(await checkpoint(page)).toEqual(stopped);
  expect(await page.evaluate(() => {
    const out: Record<string, string> = {};
    for (const [k, v] of Object.entries(localStorage)) {
      if (k !== "sqwidix:conversations_v1") out[k] = v;
    }
    return out;
  })).toEqual(Object.fromEntries([
    ...Object.entries(preferences).filter(([k]) => k !== "sqwidix:conversations_v1"),
    ["harness.studio.language.v1", "ru"],
  ]));
  expect(await page.evaluate(() => Object.keys(sessionStorage))).toEqual([KEY]);
  await button(ru, "Локальная проверка Остановлена").click();
  await button(ru, "Удалить локальную контрольную точку").click();
  expect(await stored(page)).toBeNull();
});

test("a bare command in a thread saves a generic objective, never the thread or unsent draft", async ({ page }) => {
  const title = "Private thread marker", draft = "Private draft marker";
  await saveNote(page, title);
  await page.clock.runFor(2_000);
  await expect(page.getByRole("log")).toContainText("No agent was started.");
  await send(page, "work 15 min");
  const goal = "Review this Studio workspace";
  await expect(proposal(page).getByRole("textbox", { name: "Objective" })).toHaveValue(goal);
  await editor(page).fill(draft);
  await button(proposal(page), "Start local QA").click();
  await expect(button(shift(page), "Stop local QA")).toBeVisible();
  expect((await checkpoint(page)).objective).toBe(goal);
  const raw = await stored(page);
  for (const text of [title, draft, "work 15 min", "No agent was started"]) expect(raw).not.toContain(text);
  await expect(editor(page)).toHaveValue(draft);
});

test("nine actual five-minute callbacks sample changing DOM widths and compact only the oldest passes", async ({ page }) => {
  await start(page);
  const card = shift(page), times = [NOON];
  const widths = [1280];
  const deadline = NOON + 180 * MIN;
  await button(card, "Local QA Active").click();
  // Move Date.now backwards: monotonic elapsed time still governs the interval; the deadline must not move.
  await page.clock.setSystemTime(new Date(NOON - 15 * MIN));
  for (let tick = 1; tick <= 9; tick++) {
    const width = 1280 - tick * 10;
    await page.setViewportSize({ width, height: 800 });
    await page.clock.runFor(TICK - 1_000);
    expect((await checkpoint(page)).passes, "No early or backfilled measurement").toBe(tick);
    await page.clock.runFor(1_000); // runFor delivers every scheduled callback; no fast-forward or Check now.
    times.push(NOON + tick * TICK);
    widths.push(width);
    const current = await checkpoint(page);
    expect(current).toMatchObject({ objective: GOAL, startedAt: NOON, deadline, passes: tick + 1,
      lastPassAt: times.at(-1), compactedPasses: Math.max(0, tick + 1 - 8) });
    expect(current.history.map(p => p.at)).toEqual(times.slice(-8));
    expect(current.history.map(p => p.observations.find(o => o.id === "layout")?.detail))
      .toEqual(widths.slice(-8).map(w => `width:${w}/${w}`));
    await expect(card.getByText(`Check runs: ${tick + 1}`, { exact: true })).toBeVisible();
  }
  await expect(card.getByText("Earlier runs included in totals: 2.", { exact: true })).toBeVisible();
  await expect(card.getByText("Passed: 30 · Failed: 0 · Skipped: 0", { exact: true })).toBeVisible();
  await card.getByText("Recent runs (8)", { exact: true }).click();
  expect(await card.getByRole("list").getByRole("listitem").locator("time").evaluateAll(nodes => nodes.map(n => n.getAttribute("datetime"))))
    .toEqual(times.slice(-8).reverse().map(iso));
  const compacted = await checkpoint(page);
  await page.reload();
  await page.waitForLoadState("domcontentloaded");
  await page.clock.runFor(100);
  const restoredCard = shift(page);
  await expect(button(restoredCard, "Local QA Active")).toBeVisible({ timeout: 10_000 });
  await button(restoredCard, "Local QA Active").click();
  await expect(restoredCard.getByText("Earlier runs included in totals: 2.", { exact: true })).toBeVisible();
  expect(await checkpoint(page)).toEqual(compacted); // The bounded result restores as the very same review.
  await expect(page.getByRole("log")).toHaveCount(0); // A QA-only shift never creates a fake-model thread.
});

test("hidden and unloaded renderers do not backfill; a closed tab does not hand off its checkpoint", async ({ page, context }, info) => {
  await start(page);
  const first = await checkpoint(page);
  // Headless Chromium keeps tabs visible even with another tab in front. Simulate ONLY the
  // visibility signal here; the actual event listener, scheduler, DOM audits and storage are untouched.
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.clock.runFor(31 * MIN);
  expect(await checkpoint(page)).toEqual(first);
  await page.evaluate(() => {
    Reflect.deleteProperty(document, "visibilityState");
    document.dispatchEvent(new Event("visibilitychange"));
  });
  const beforeUnload = await checkpoint(page);
  expect(beforeUnload.history.map(p => p.at)).toEqual([NOON, NOON + 31 * MIN]);
  expect(beforeUnload).toMatchObject({
    version: 2, status: "active", passes: 2, startedAt: NOON, deadline: NOON + 180 * MIN, updatedAt: NOON + 31 * MIN, lastPassAt: NOON + 31 * MIN,
  });

  // Really unload Studio while keeping this tab's sessionStorage. No Studio document exists during the gap.
  await page.goto("about:blank");
  await page.clock.runFor(20 * MIN);
  await page.goto("/");
  try {
    await expect(button(shift(page), "Stop local QA")).toBeVisible();
  } catch (error) {
    try {
      const diagnostic = await activeResumeDiagnostic(page, beforeUnload);
      console.log("active-resume-diagnostic: " + JSON.stringify(diagnostic));
    } catch {
      console.log("active-resume-diagnostic: unavailable");
      // A diagnostic failure must never replace the original role/locator failure.
    }
    throw error;
  }
  const resumed = await checkpoint(page);
  expect(resumed).toMatchObject({ status: "active", objective: GOAL, startedAt: NOON, deadline: NOON + 180 * MIN, passes: 3, lastPassAt: NOON + 51 * MIN });
  expect(resumed.updatedAt).toBeGreaterThan(NOON + 50 * MIN);
  expect(resumed.history.map(p => p.at)).toEqual([NOON, NOON + 31 * MIN, NOON + 51 * MIN]);
  expect(resumed.history.slice(0, beforeUnload.history.length)).toEqual(beforeUnload.history);
  await page.goto("about:blank");
  await page.clock.runFor(130 * MIN); // Reopen past the original deadline: not even one catch-up pass.
  await page.goto("/");
  await button(shift(page), "Local QA Completed").click();
  await expect(shift(page).getByText("Check runs: 3", { exact: true })).toBeVisible();
  await expect(shift(page).locator(`time[datetime="${iso(NOON + 180 * MIN)}"]`)).toBeVisible();
  const completed = await checkpoint(page);
  expect(completed).toEqual({ ...resumed, status: "completed", updatedAt: resumed.deadline });
  await page.clock.setSystemTime(new Date(NOON + 60 * MIN));
  await page.reload(); // A wall-clock correction cannot resurrect the observed completion.
  expect(await checkpoint(page)).toEqual(completed);
  await page.waitForLoadState("domcontentloaded");
  await page.clock.runFor(100);
  try {
    await expect(button(shift(page), "Local QA Completed")).toBeVisible({ timeout: 10_000 });
  } catch (error) {
    try {
      const diagnostic = await page.evaluate(() => {
        const canvas = document.querySelector("main.st-canvas");
        const card = document.querySelector('.hc-chat section.qs-card[aria-label="Local QA shift"]');
        const toggles = [...document.querySelectorAll<HTMLButtonElement>(".hc-chat section.qs-card button.qs-toggle")];
        const completedToggle = toggles.find(toggle => toggle.querySelector(".qs-state")?.textContent === "Completed");
        const style = completedToggle ? getComputedStyle(completedToggle) : null;
        const rect = completedToggle?.getBoundingClientRect();
        const finite = (value: number) => Number.isFinite(value) ? value : null;
        return {
          chatCount: document.querySelectorAll(".hc-chat").length,
          composerCount: document.querySelectorAll(".hc-chat .hc-composer").length,
          canvasCount: document.querySelectorAll("main.st-canvas").length,
          canvasInert: canvas ? canvas.hasAttribute("inert") : null,
          qaCardCount: document.querySelectorAll(".hc-chat section.qs-card").length,
          qaRegionCount: document.querySelectorAll('.hc-chat section.qs-card[aria-label="Local QA shift"]').length,
          qaRegionClasses: card ? [...card.classList] : [],
          qaToggleCount: toggles.length,
          completedToggleCount: toggles.filter(toggle => toggle.querySelector(".qs-state")?.textContent === "Completed").length,
          completedToggleClasses: completedToggle ? [...completedToggle.classList] : [],
          completedToggleDisplay: style?.display ?? null,
          completedToggleVisibility: style?.visibility ?? null,
          completedToggleBox: rect ? {
            x: finite(rect.x), y: finite(rect.y), width: finite(rect.width), height: finite(rect.height),
          } : null,
        };
      });
      console.log(`completed-reload-diagnostic: ${JSON.stringify(diagnostic)}`);
      await info.attach("completed-reload-diagnostic", { body: JSON.stringify(diagnostic, null, 2), contentType: "application/json" });
    } catch {
      console.log("completed-reload-diagnostic: unavailable");
      // A diagnostic failure must never replace the original role/locator failure.
    }
    throw error;
  }
  expect(await checkpoint(page)).toEqual(completed);
  await page.close();
  const fresh = await context.newPage();
  await fresh.goto("/");
  await expect(editor(fresh)).toBeVisible();
  await expect(shift(fresh)).toHaveCount(0);
  expect(await stored(fresh)).toBeNull();
});
