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
const emittedShiftModulePath = /^\/assets\/ShiftPanel-[A-Za-z0-9_-]+\.js$/;
const observedShiftModules = new WeakMap<Page, Set<string>>();
const lifecycleRecordsKey = "__SQWIDIX_QA_LIFECYCLE_RECORDS__";
const lifecycleStages = ["lazy-factory", "lazy-fulfilled", "lazy-rejected", "proposal-commit", "proposal-cleanup", "summary-commit", "summary-cleanup", "empty-commit", "empty-cleanup"];

const test = base.extend({
  page: async ({ page, context, baseURL }, use) => {
    const problems: string[] = [];
    const origin = new URL(baseURL!).origin;
    const observe = (p: Page) => {
      const modules = new Set<string>();
      observedShiftModules.set(p, modules);
      p.on("response", response => {
        const request = response.request(), url = new URL(response.url());
        // Retain only observed script URL metadata from this build's existing local static boundary.
        if (request.method() === "GET" && request.resourceType() === "script" && url.origin === origin
          && !url.username && !url.password && !url.search && !url.hash && emittedShiftModulePath.test(url.pathname)) {
          modules.add(url.href);
        }
      });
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
      // Enable bounded lifecycle observations only. This is never a mounted/ready flag.
      Object.defineProperty(window, "__SQWIDIX_QA_LIFECYCLE_DIAGNOSTICS__", { value: true });
      const records: { stage: string; at: number | null }[] = [];
      Object.defineProperty(window, "__SQWIDIX_QA_LIFECYCLE_RECORDS__", { value: records });
      const monotonic = performance.now();
      records.push({ stage: "bootstrap-sentinel", at: Number.isFinite(monotonic) ? Math.round(monotonic * 1000) / 1000 : null });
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
    // Prove this fixture realm's typed channel by consuming only its own one explicit sentinel.
    const bootstrap = await page.evaluate(({ key, sentinel }) => {
      const records = Reflect.get(window, key) as { stage?: unknown; at?: unknown }[] | unknown;
      if (!Array.isArray(records)) return { bufferArray: false, readCount: -1, fieldsValid: false, ownSentinelRemoved: false };
      let readCount = 0, fieldsValid = true;
      for (let index = records.length - 1; index >= 0; index--) {
        const entry = records[index];
        if (!entry || entry.stage !== sentinel) continue;
        if (Object.keys(entry).length !== 2 || (entry.at !== null && (typeof entry.at !== "number" || !Number.isFinite(entry.at)))) fieldsValid = false;
        readCount++;
        records.splice(index, 1);
      }
      return { bufferArray: true, readCount, fieldsValid, ownSentinelRemoved: records.every(entry => !entry || entry.stage !== sentinel) };
    }, { key: lifecycleRecordsKey, sentinel: "bootstrap-sentinel" });
    expect(bootstrap, "Local QA fixture needs exactly one typed bootstrap record, not a readiness mark").toEqual({
      bufferArray: true, readCount: 1, fieldsValid: true, ownSentinelRemoved: true,
    });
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
async function qaLifecycleObservations(page: Page) {
  // Read typed records synchronously from this document, never the native Performance Timeline.
  return page.evaluate(({ key, stages }) => {
    const records = Reflect.get(window, key) as { stage: string; at: number | null }[] | unknown;
    if (!Array.isArray(records)) return [];
    const allowed = new Set(stages);
    return records.slice(0, 64).filter(entry => entry && allowed.has(entry.stage) &&
      (entry.at === null || (typeof entry.at === "number" && Number.isFinite(entry.at))));
  }, { key: lifecycleRecordsKey, stages: lifecycleStages });
}
async function qaRenderInvocations(page: Page) {
  // Only exact, bounded invocation records are returned; lifecycle records remain a separate type.
  return page.evaluate(key => {
    const records = Reflect.get(window, key) as unknown;
    if (!Array.isArray(records)) return [];
    const observations: { kind: "render-entry"; branch: "proposal" | "summary" | "empty"; at: number | null }[] = [];
    for (const value of records.slice(0, 64)) {
      if (typeof value !== "object" || value === null || Array.isArray(value)) continue;
      const entry = value as Record<string, unknown>, keys = Object.keys(entry);
      if (keys.length !== 3 || !["kind", "branch", "at"].every(key => keys.includes(key))) continue;
      const branch = entry.branch, at = entry.at;
      if (entry.kind !== "render-entry" || (branch !== "proposal" && branch !== "summary" && branch !== "empty")) continue;
      if (at !== null && (typeof at !== "number" || !Number.isFinite(at))) continue;
      observations.push({ kind: "render-entry", branch, at });
    }
    return observations;
  }, lifecycleRecordsKey);
}
async function qaDiagnosticSequence(page: Page) {
  // Preserve shared-buffer order without exposing any payload other than known diagnostic enums.
  return page.evaluate(({ key, stages }) => {
    const records = Reflect.get(window, key) as unknown;
    if (!Array.isArray(records)) return [];
    const allowed = new Set(stages), sequence: string[] = [];
    for (const value of records.slice(0, 64)) {
      if (typeof value !== "object" || value === null || Array.isArray(value)) continue;
      const entry = value as Record<string, unknown>, at = entry.at;
      if (at !== null && (typeof at !== "number" || !Number.isFinite(at))) continue;
      if (typeof entry.stage === "string" && allowed.has(entry.stage)) {
        sequence.push(entry.stage);
        continue;
      }
      const keys = Object.keys(entry), branch = entry.branch;
      if (keys.length === 3 && ["kind", "branch", "at"].every(key => keys.includes(key)) &&
        entry.kind === "render-entry" && (branch === "proposal" || branch === "summary" || branch === "empty")) {
        sequence.push(`render-entry:${branch}`);
      }
    }
    return sequence;
  }, { key: lifecycleRecordsKey, stages: lifecycleStages });
}
async function logQAPanelObservations(page: Page) {
  try {
    const [lifecycle, renderInvocations] = await Promise.all([qaLifecycleObservations(page), qaRenderInvocations(page)]);
    console.log("qa-lifecycle-observations: " + JSON.stringify(lifecycle));
    console.log("qa-render-invocations: " + JSON.stringify(renderInvocations));
  } catch {
    console.log("qa-lifecycle-observations: unavailable");
    console.log("qa-render-invocations: unavailable");
  }
}
const diagnosticRecord = (value: unknown): Record<string, unknown> | null =>
  typeof value === "object" && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : null;
const diagnosticInteger = (value: unknown): number | null =>
  typeof value === "number" && Number.isFinite(value) && Number.isInteger(value) ? value : null;
type QATargetName = "Stop local QA" | "Local QA Active" | "Local QA Completed";
type QAReturnExpectation = {
  at: number;
  before: QualityShift;
  status: "active" | "completed";
  passes: number;
  name: QATargetName;
  timestamps?: number[];
  lastPassAt?: number | null;
  updatedAt?: number;
};

// Read-only failure evidence. Never log raw storage, objective text, HTML or exception text.
async function qaReturnDiagnostic(page: Page, expected: QAReturnExpectation) {
  const sample = await page.evaluate(({ key, name }) => {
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
    const target = name === "Stop local QA" ? stops[0] ?? null : toggle;
    const style = target ? getComputedStyle(target) : null;
    const rect = target?.getBoundingClientRect() ?? null;
    const finite = (value: number) => Number.isFinite(value) ? value : null;
    const language = document.documentElement.lang.trim().toLowerCase();
    const displays = new Set(["none", "inline", "inline-block", "block", "flex", "inline-flex", "grid", "inline-grid", "contents"]);
    const ready = document.readyState;
    const visible = document.visibilityState;
    return {
      storage: { read: storageRead, raw, length },
      documentReadyState: ready === "loading" || ready === "interactive" || ready === "complete" ? ready : "unknown",
      visibilityState: visible === "visible" || visible === "hidden" || visible === "prerender" || visible === "unloaded" ? visible : "unknown",
      rootCount: document.querySelectorAll("#root").length,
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
      targetHasExactLabel: target ? target.getAttribute("aria-label") === name : null,
      targetDisplay: style?.display === undefined ? null : displays.has(style.display) ? style.display : "other",
      targetVisibility: style?.visibility === "visible" || style?.visibility === "hidden" || style?.visibility === "collapse" ? style.visibility : style?.visibility === undefined ? null : "other",
      targetBox: rect ? { x: finite(rect.x), y: finite(rect.y), width: finite(rect.width), height: finite(rect.height) } : null,
    };
  }, { key: KEY, name: expected.name });

  let checkpointReadState: "unreadable" | "missing" | "invalid-json" | "oversize" | "rejected" | "readable" =
    sample.storage.read === "unreadable" ? "unreadable" : sample.storage.length === null ? "missing" : sample.storage.length > 32_000 ? "oversize" : "rejected";
  let restored: QualityShift | null = null, parsed: Record<string, unknown> | null = null;
  if (sample.storage.read === "ok" && sample.storage.raw !== null && sample.storage.length !== null && sample.storage.length <= 32_000) {
    try {
      const value: unknown = JSON.parse(sample.storage.raw);
      parsed = diagnosticRecord(value);
      try {
        // The actual production decoder is probed without writing the browser clock/state.
        restored = restoreShift(value, expected.at);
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
  const historyPrefixMatches = history ? history.length >= expected.before.history.length &&
    expected.before.history.every((entry, index) => JSON.stringify(history[index]) === JSON.stringify(entry)) : null;
  const expectedTimestamps = expected.timestamps ?? expected.before.history.map(entry => entry.at);
  const expectedHistoryMatches = history ? history.length === expectedTimestamps.length &&
    expectedTimestamps.every((at, index) => diagnosticInteger(diagnosticRecord(history[index])?.at) === at) : null;
  const statusMatches = restored ? restored.status === expected.status : null;
  const passCountMatches = restored ? restored.passes === expected.passes : null;
  const lastPassMatches = restored && expected.lastPassAt !== undefined ? restored.lastPassAt === expected.lastPassAt : null;
  const updatedAtMatches = restored && expected.updatedAt !== undefined ? restored.updatedAt === expected.updatedAt : null;
  const restoreMatchesExpected = restored ? statusMatches === true && passCountMatches === true &&
    lastPassMatches !== false && updatedAtMatches !== false && expectedHistoryMatches === true && restored.version === 2 &&
    restored.objective === expected.before.objective && restored.startedAt === expected.before.startedAt && restored.deadline === expected.before.deadline : null;
  return {
    checkpointReadState,
    rawEqualsBefore: sample.storage.raw === null ? null : sample.storage.raw === JSON.stringify(expected.before),
    rawStatus: rawStatus === "active" || rawStatus === "stopped" || rawStatus === "completed" ? rawStatus : parsed ? "unknown" : null,
    rawPasses,
    rawUpdatedAt: diagnosticInteger(parsed?.updatedAt),
    rawLastPassAt,
    historyTimestamps: history?.slice(0, 8).map(entry => diagnosticInteger(diagnosticRecord(entry)?.at)) ?? null,
    historyPrefixMatches,
    expectedHistoryMatches,
    restoredStatus: restored?.status ?? null,
    restoredPasses: restored?.passes ?? null,
    restoredUpdatedAt: restored?.updatedAt ?? null,
    restoredLastPassAt: restored?.lastPassAt ?? null,
    restoredCompactedPasses: restored?.compactedPasses ?? null,
    restoredHistoryTimestamps: restored?.history.slice(0, 8).map(entry => entry.at) ?? null,
    statusMatches,
    passCountMatches,
    lastPassMatches,
    updatedAtMatches,
    restoreMatchesExpected,
    expectedRoleCount: await page.getByRole("button", { name: expected.name, exact: true }).count(),
    checkpointLength: sample.storage.length,
    storageRead: sample.storage.read,
    documentReadyState: sample.documentReadyState,
    visibilityState: sample.visibilityState,
    rootCount: sample.rootCount,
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
    targetHasExactLabel: sample.targetHasExactLabel,
    targetDisplay: sample.targetDisplay,
    targetVisibility: sample.targetVisibility,
    targetBox: sample.targetBox,
  };
}
function expectCheckpointReadable(snapshot: QualityShift) {
  expect(restoreShift(snapshot, snapshot.updatedAt)).toEqual(snapshot);
}

async function start(page: Page) {
  try {
    await send(page, COMMAND);
    await button(proposal(page), "Start local QA").click();
    await expect(button(shift(page), "Stop local QA")).toBeVisible();
  } catch (error) {
    await logQAPanelObservations(page);
    throw error;
  }
}
async function inlineAboveComposer(card: Locator, field: Locator) {
  const [box, input] = await Promise.all([card.boundingBox(), field.boundingBox()]);
  expect(box).not.toBeNull();
  expect(input).not.toBeNull();
  expect(box!.y + box!.height, "QA must not cover the composer").toBeLessThanOrEqual(input!.y);
  expect(Math.min(box!.x + box!.width, input!.x + input!.width)).toBeGreaterThan(Math.max(box!.x, input!.x));
}
async function finishShiftPanelLoading(page: Page, card: Locator) {
  const loading = page.locator(".hc-chat").getByRole("status").filter({ hasText: /^(Loading local QA…|Загрузка локальной проверки…)$/ });
  // `.hc-chat` is the actual EN/RU task container; pending UI is a status, not a named QA region.
  // The real readiness boundary is the fallback disappearing when the lazy component commits.
  // pauseAt holds deferred callbacks; flush only currently due work with zero milliseconds of
  // advancement so the QA epoch and pass counts cannot be advanced as a timing workaround.
  await expect(card.or(loading).first()).toBeVisible();
  if (await loading.isVisible()) {
    const before = await page.evaluate(() => Date.now());
    let moduleURL: string | undefined;
    await expect.poll(() => {
      const urls = [...(observedShiftModules.get(page) ?? new Set<string>())];
      moduleURL = urls.length === 1 ? urls[0] : undefined;
      return urls.length;
    }, "Exactly one same-origin emitted ShiftPanel script must identify the lazy module").toBe(1);
    if (!moduleURL) throw new Error("Refusing an unobserved or ambiguous ShiftPanel module import");
    const settlement = page.evaluate(async url => {
      try { await import(url); return "fulfilled"; }
      catch { return "rejected"; }
    }, moduleURL);
    // expect.poll supplies the existing 4s assertion bound even if native module loading remains pending.
    await expect.poll(() => settlement, "The observed ShiftPanel module must resolve, not merely exist").toBe("fulfilled");
    // Drive the explicit 300 ms Suspense fallback-retry throttle, not a convenience wait.
    await page.clock.runFor(300);
    expect(await page.evaluate(() => Date.now())).toBe(before + 300);
  }
  try {
    await expect(loading).toHaveCount(0);
    await expect(card).toBeVisible();
  } catch (error) {
    await logQAPanelObservations(page);
    throw error;
  }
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
  await finishShiftPanelLoading(page, ru);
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

test("diagnostic marks follow lazy completion, render entry and the real panel commit", async ({ page }) => {
  await start(page); // The real QA region and Stop control must be visible before reading diagnostics.
  const [observations, invocations, sequence] = await Promise.all([qaLifecycleObservations(page), qaRenderInvocations(page), qaDiagnosticSequence(page)]);
  const stages = observations.map(entry => entry.stage);
  expect(observations.length).toBeLessThanOrEqual(64);
  expect(invocations.length).toBeLessThanOrEqual(64);
  const factory = stages.indexOf("lazy-factory"), fulfilled = stages.indexOf("lazy-fulfilled"), committed = stages.indexOf("summary-commit");
  expect(factory).toBeGreaterThanOrEqual(0);
  expect(fulfilled).toBeGreaterThan(factory);
  expect(committed).toBeGreaterThan(fulfilled);
  expect(stages).not.toContain("lazy-rejected");
  expect(invocations.some(entry => entry.branch === "summary")).toBe(true);
  const tracedFactory = sequence.indexOf("lazy-factory"), tracedFulfilled = sequence.indexOf("lazy-fulfilled");
  const tracedEntry = sequence.indexOf("render-entry:summary"), tracedCommit = sequence.indexOf("summary-commit");
  expect(tracedFactory).toBeGreaterThanOrEqual(0);
  expect(tracedFulfilled).toBeGreaterThan(tracedFactory);
  expect(tracedEntry).toBeGreaterThan(tracedFulfilled);
  expect(tracedCommit).toBeGreaterThan(tracedEntry);
  const before = await checkpoint(page);
  await button(shift(page), "Stop local QA").click();
  const after = await checkpoint(page);
  expect(after).toMatchObject({ status: "stopped", deadline: before.deadline, passes: before.passes, history: before.history });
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
  expectCheckpointReadable(compacted);
  const compactedExpectation: QAReturnExpectation = {
    at: compacted.updatedAt, before: compacted, status: "active", passes: 10, name: "Local QA Active",
  };
  await page.reload();
  await page.waitForLoadState("domcontentloaded");
  const restoredCard = shift(page);
  await finishShiftPanelLoading(page, restoredCard);
  try {
    await expect(button(restoredCard, "Local QA Active")).toBeVisible({ timeout: 10_000 });
  } catch (error) {
    try {
      console.log("compacted-resume-diagnostic: " + JSON.stringify(await qaReturnDiagnostic(page, compactedExpectation)));
    } catch {
      console.log("compacted-resume-diagnostic: unavailable");
    }
    throw error;
  }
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
  expectCheckpointReadable(beforeUnload);
  const activeExpectation: QAReturnExpectation = {
    at: NOON + 51 * MIN,
    before: beforeUnload,
    status: "active",
    passes: 3,
    name: "Stop local QA",
    timestamps: [NOON, NOON + 31 * MIN, NOON + 51 * MIN],
    lastPassAt: NOON + 51 * MIN,
  };

  // Really unload Studio while keeping this tab's sessionStorage. No Studio document exists during the gap.
  await page.goto("about:blank");
  await page.clock.runFor(20 * MIN);
  await page.goto("/");
  try {
    await finishShiftPanelLoading(page, shift(page));
    await expect(button(shift(page), "Stop local QA")).toBeVisible();
  } catch (error) {
    try {
      const diagnostic = await qaReturnDiagnostic(page, activeExpectation);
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
  expectCheckpointReadable(resumed);
  const deadlineExpectation: QAReturnExpectation = {
    at: NOON + 181 * MIN,
    before: resumed,
    status: "completed",
    passes: 3,
    name: "Local QA Completed",
    lastPassAt: resumed.lastPassAt,
    updatedAt: resumed.deadline,
  };
  await page.goto("about:blank");
  await page.clock.runFor(130 * MIN); // Reopen past the original deadline: not even one catch-up pass.
  await page.goto("/");
  try {
    await finishShiftPanelLoading(page, shift(page));
    await button(shift(page), "Local QA Completed").click();
  } catch (error) {
    try {
      console.log("deadline-return-diagnostic: " + JSON.stringify(await qaReturnDiagnostic(page, deadlineExpectation)));
    } catch {
      console.log("deadline-return-diagnostic: unavailable");
    }
    throw error;
  }
  await expect(shift(page).getByText("Check runs: 3", { exact: true })).toBeVisible();
  await expect(shift(page).locator(`time[datetime="${iso(NOON + 180 * MIN)}"]`)).toBeVisible();
  const completed = await checkpoint(page);
  expect(completed).toEqual({ ...resumed, status: "completed", updatedAt: resumed.deadline });
  expectCheckpointReadable(completed);
  const completedExpectation: QAReturnExpectation = {
    at: NOON + 60 * MIN,
    before: completed,
    status: "completed",
    passes: 3,
    name: "Local QA Completed",
    lastPassAt: completed.lastPassAt,
    updatedAt: completed.updatedAt,
  };
  await page.clock.setSystemTime(new Date(NOON + 60 * MIN));
  await page.reload(); // A wall-clock correction cannot resurrect the observed completion.
  expect(await checkpoint(page)).toEqual(completed);
  await page.waitForLoadState("domcontentloaded");
  try {
    await finishShiftPanelLoading(page, shift(page));
    await expect(button(shift(page), "Local QA Completed")).toBeVisible({ timeout: 10_000 });
  } catch (error) {
    try {
      const diagnostic = await qaReturnDiagnostic(page, completedExpectation);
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
