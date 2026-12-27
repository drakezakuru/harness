import { test, expect, type Page } from "@playwright/test";
import { openCycleDetails } from "./composer-launch";

// Only a local metadata/picker double: no credentials, processes, writes or server calls.
test("a long diagnostic preserves line breaks and keeps its dismissal reachable on a small screen", async ({page}) => {
  await page.setViewportSize({width:390,height:568});
  const text = ["Could not open the local picker.", ...Array.from({length:80},(_,i)=>`Problem on line ${i+1}: restart the dialog and retry.`)].join("\n");
  await page.addInitScript(message => {
    Object.defineProperty(window,"harnessDesktop",{value:{
      rpc: async (r:{type:string}) => {
        if(r.type==="folder.choose") return {ok:false,error:{category:"unavailable",code:"dialog",message,exitCode:null}};
        if(r.type==="folder.list") return {ok:true,data:[]};
        if(r.type==="app.info") return {ok:true,data:{version:"1",platform:"test",profile:"missing",cli:"harness",operations:[]}};
        throw Error("Unexpected request");
      },onEvent:()=>()=>{}
    }});
  },text);
  await page.goto("/");
  await page.getByRole("button",{name:"Open navigation",exact:true}).click();
  await page.getByRole("button",{name:"Choose folder",exact:true}).click();
  const message=page.getByRole("status");
  await expect(message).toHaveText(text);
  const dismiss=page.getByRole("button",{name:"Dismiss notification",exact:true});
  await expect(dismiss).toBeInViewport({ratio:1});
  await expect(message).toHaveCSS("white-space","pre-wrap");
  const box=await message.boundingBox();
  expect(box!.y).toBeGreaterThanOrEqual(0);
  expect(box!.height).toBeLessThan(300);
  expect(await message.evaluate(el=>el.scrollHeight>el.clientHeight)).toBe(true);
  await dismiss.click();
  await expect(message).toHaveCount(0);
});

type FixtureOptions = { archived?: boolean; finishOn?: "start" | "presets" };
const outcomeKey = "sqwidix:cycle_outcome_notice_v1";

/** Uses only the existing public desktop bridge; no event-dispatch global or renderer bypass. */
async function cycleBridge(page: Page, options: FixtureOptions) {
  await page.addInitScript(opts => {
    const folderId = "a3557a15-d28c-40dc-9cef-0920afc35747";
    const folderToken = "sha256:0123456789abcdef";
    const retainedStatus = "sqwidix:test_cycle_outcome_status";
    const listeners = new Set<(event: unknown) => void>();
    let active: { cycle: string; streamId: string; finished: boolean } | null = null;
    const archived = { cycle: "cycle-archived", folderId, folderToken, state: "completed", last_seq: 20 };
    let rows: Record<string, unknown>[] = opts.archived ? [archived] : [];
    try {
      if (localStorage.getItem("sqwidix:test_cycle_outcome_real") !== "true") localStorage.removeItem(retainedStatus);
      const retained = localStorage.getItem(retainedStatus);
      if (retained) rows = JSON.parse(retained) as Record<string, unknown>[];
      localStorage.setItem("sqwidix:test_cycle_outcome_real", "true");
      localStorage.setItem("sqwidix:cycles_real", "true");
    } catch { /* The fixture remains usable in memory. */ }
    const remember = () => {
      try { localStorage.setItem(retainedStatus, JSON.stringify(rows)); } catch { /* In-memory fixture fallback. */ }
    };
    const emit = (event: unknown) => { for (const listener of listeners) listener(event); };
    const emitCycle = (cycle: string, event: string, seq: number, fields: Record<string, unknown> = {}) => {
      emit({ kind: "cycle", cycle, folderId, envelope: {
        v: 1, event, event_id: `ev-${cycle}-${seq}`, cycle, seq, ...fields,
      } });
    };
    const finish = () => {
      if (!active || active.finished) return;
      const { cycle, streamId } = active;
      active.finished = true;
      const fields = { partial: false, stop_reason: "finish", summary: "HOSTILE-SUMMARY" };
      rows = [{ cycle, folderId, folderToken, state: "completed", last_seq: 2 }, ...rows.filter(row => row.cycle !== cycle)];
      remember();
      emitCycle(cycle, "finished", 2, fields);
      emitCycle(cycle, "finished", 2, fields); // exact replay: existing stream and notice dedup both apply
      emit({ kind: "state", state: "ended", streamId, op: "cycle.start" });
    };
    const frame = (op: string, fields: Record<string, unknown>) => ({
      ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" },
    });
    Object.defineProperty(window, "harnessDesktop", { value: {
      onEvent(callback: (event: unknown) => void) { listeners.add(callback); return () => listeners.delete(callback); },
      async rpc(request: { type: string; op?: string; folderId?: string; params?: Record<string, unknown> }) {
        if (request.type === "app.info") return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [] } };
        if (request.type === "folder.list") return { ok: true, data: [{ id: folderId, name: "Outcome fixture" }] };
        if (request.type === "invoke" && request.op === "cycle.status") return frame(request.op, { cycles: rows });
        if (request.type === "invoke" && request.op === "cycle.grant") return frame(request.op, { folderToken });
        if (request.type === "invoke" && request.op === "presets.list") {
          setTimeout(finish, 0);
          return frame(request.op, { presets: [] });
        }
        if (request.type === "stream.start" && request.op === "cycle.start") {
          const cycle = String(request.params?.cycle ?? "");
          const streamId = `stream-${cycle}`;
          active = { cycle, streamId, finished: false };
          rows = [{ cycle, folderId, folderToken, state: "running", last_seq: 1 }, ...rows.filter(row => row.cycle !== cycle)];
          remember();
          setTimeout(() => {
            emitCycle(cycle, "cycle.started", 1);
            if (opts.finishOn === "start") setTimeout(finish, 0);
          }, 0);
          return { ok: true, data: { streamId } };
        }
        throw new Error(`Unexpected cycle fixture request: ${request.type}`);
      },
    } });
  }, options);
}

async function launchCycle(page: Page, name: "Message" | "Сообщение") {
  const editor = page.getByRole("textbox", { name, exact: true });
  await editor.fill("Synthetic outcome fixture");
  await editor.press("Enter");
}

test("a completed run stays passive around Settings, deduplicates replay, and persists Dismiss", async ({ page }) => {
  await cycleBridge(page, { finishOn: "presets" });
  await page.goto("/");
  await launchCycle(page, "Message");
  await expect(page.locator(".hc-send.hc-send-stop")).toBeVisible();
  expect(await page.getByTestId("cycle-outcome-notice").count()).toBe(0);

  const opener = page.getByRole("button", { name: "Settings", exact: true });
  await opener.click();
  const settings = page.getByRole("dialog", { name: "Settings", exact: true });
  const presets = settings.getByRole("tab", { name: "Presets", exact: true });
  await presets.click();
  const refreshPresets = settings.getByRole("button", { name: "Refresh", exact: true });
  await refreshPresets.click();
  const notice = page.getByTestId("cycle-outcome-notice");
  await expect(notice).toHaveCount(1);
  await expect(notice.locator("span")).toHaveText("Cycle completed");
  await expect(notice).toHaveAttribute("role", "status");
  await expect(notice).toHaveAttribute("aria-live", "off");
  await expect(notice).not.toContainText("HOSTILE-SUMMARY");
  await expect(refreshPresets).toBeFocused();
  expect(await settings.evaluate(element => element.contains(document.activeElement))).toBe(true);

  await settings.getByRole("button", { name: /Back to work/ }).click();
  await expect(opener).toBeFocused();
  await expect(notice).toHaveCount(1);
  await notice.getByRole("button", { name: "Dismiss", exact: true }).click();
  await expect(notice).toHaveCount(0);
  const persisted = await page.evaluate(key => JSON.parse(localStorage.getItem(key) ?? "null"), outcomeKey);
  expect(persisted.records).toEqual([expect.objectContaining({ seq: 2, kind: "completed", dismissed: true })]);
  expect(JSON.stringify(persisted)).not.toContain("HOSTILE-SUMMARY");

  await page.reload();
  await openCycleDetails(page);
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("completed");
  await expect(page.getByTestId("cycle-outcome-notice")).toHaveCount(0);

  // The old dismissal does not suppress an independently launched nonterminal -> terminal run.
  await launchCycle(page, "Message");
  await opener.click();
  await settings.getByRole("tab", { name: "Presets", exact: true }).click();
  await settings.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(page.getByTestId("cycle-outcome-notice")).toHaveCount(1);
});

test("a cold archived terminal is silent, while a later real stream transition is the positive control", async ({ page }) => {
  await cycleBridge(page, { archived: true, finishOn: "start" });
  await page.goto("/");
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toBeVisible();
  await openCycleDetails(page);
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("completed");
  await expect(page.getByTestId("cycle-outcome-notice")).toHaveCount(0);
  await expect.poll(() => page.evaluate(key => JSON.parse(localStorage.getItem(key) ?? "null")?.records?.length ?? 0, outcomeKey)).toBe(1);
  await page.reload();
  await openCycleDetails(page);
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("completed");
  await expect(page.getByTestId("cycle-outcome-notice")).toHaveCount(0);

  await launchCycle(page, "Message");
  const notice = page.getByTestId("cycle-outcome-notice");
  await expect(notice).toHaveCount(1);
  await expect(notice.locator("span")).toHaveText("Cycle completed");
  await page.reload(); // cold terminal rehydration without Dismiss still does not re-emit
  await openCycleDetails(page);
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("completed");
  await expect(page.getByTestId("cycle-outcome-notice")).toHaveCount(0);
});

test.describe("Russian cycle outcome", () => {
  test.use({ locale: "ru-RU" });
  test("uses concise Russian state copy and does not re-emit a cold terminal", async ({ page }) => {
    await cycleBridge(page, { finishOn: "start" });
    await page.goto("/");
    await launchCycle(page, "Сообщение");
    const notice = page.getByTestId("cycle-outcome-notice");
    await expect(notice.locator("span")).toHaveText("Цикл завершён");
    await expect(notice.getByRole("button", { name: "Скрыть", exact: true })).toBeVisible();
    await page.reload();
    await openCycleDetails(page);
    await expect(page.getByRole("region", { name: /^Cycle status|Статус цикла$/ })).toContainText("completed");
    await expect(page.getByTestId("cycle-outcome-notice")).toHaveCount(0);
  });
});
