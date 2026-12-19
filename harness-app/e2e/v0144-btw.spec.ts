import { expect, test } from "@playwright/test";
import { saveNote } from "./composer-note";

test("a side question is ephemeral and Escape dismisses it", async ({ page }) => {
  await page.goto("/");
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await input.fill("/btw What is next?");
  await input.press("Enter");
  const answer = page.getByRole("complementary", { name: "Side question (/btw)" });
  await expect(answer).toContainText("What is next?");
  await expect(input).toBeEmpty();
  await input.press("Escape");
  await expect(answer).toHaveCount(0);
  await expect(page.getByRole("log").filter({ hasText: "What is next?" })).toHaveCount(0);
});

test("quotes a selected assistant fragment without posting it", async ({ page }) => {
  await page.goto("/");
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await saveNote(page, "Keep a local note");
  const paragraph = page.locator("[data-assistant-id] .hc-markdown p").first();
  await expect(paragraph).toBeVisible();
  const quoted = await paragraph.evaluate(el => {
    const range = document.createRange();
    range.selectNodeContents(el);
    const selection = getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    document.dispatchEvent(new Event("selectionchange"));
    return selection.toString().trim();
  });
  expect(quoted.length).toBeGreaterThan(0);
  await page.getByRole("button", { name: "Quote into input" }).click();
  expect(await input.inputValue()).toContain(`> ${quoted}`);
  await expect(input).toBeFocused();
  await expect(page.getByRole("navigation", { name: "Checkpoint rail" }).getByRole("button").first()).toBeVisible();
});

test("real-cycle bridge events show a stall, a file claim, and actionable suggestions", async ({ page }) => {
  await page.addInitScript(() => {
    const folderId = "a3557a15-d28c-40dc-9cef-0920afc35747";
    const cycle = "cycle-fixture";
    localStorage.setItem("sqwidix:cycles_real", "true");
    const listeners = new Set<(e: unknown) => void>();
    const target = window as unknown as {
      harnessDesktop: unknown; dispatchFixture: (event: string, seq: number, fields: object) => void;
    };
    target.dispatchFixture = (event, seq, fields) => {
      for (const emit of listeners) emit({ kind: "cycle", cycle, folderId, envelope: { cycle, event, seq, ...fields } });
    };
    target.harnessDesktop = {
      onEvent(callback: (e: unknown) => void) { listeners.add(callback); return () => listeners.delete(callback); },
      async rpc(req: { type: string; op?: string }) {
        if (req.type === "app.info") return { ok: true, data: { version: "1", profile: "missing", platform: "linux", operations: [] } };
        if (req.type === "folder.list") return { ok: true, data: [{ id: folderId, name: "Fixture repo" }] };
        if (req.type === "invoke" && req.op === "cycle.status") return { ok: true, data: { ok: true, op: req.op, text: "", exitCode: 0, frames: [{
          type: "cycle.status", cycles: [{ cycle, folderId, state: "running", last_seq: 1, folderToken: "sha256:0123456789abcdef" }],
        }] } };
        return { ok: false, error: { category: "conflict", code: "fixture", message: "Unsupported fixture request", exitCode: null } };
      },
    };
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Open right pane", exact: true }).click();
  await expect(page.getByRole("region", { name: "Cycle status" })).toContainText("running");
  await page.evaluate(() => {
    const bridge = window as unknown as { dispatchFixture: (event: string, seq: number, fields: object) => void };
    bridge.dispatchFixture("heartbeat", 2, { idle: "stalled", claims: [
      { path: "notes.txt", worker_id: "worker-2", tab_id: "other-tab", expires_at: Date.now() / 1000 + 60 },
    ] });
  });
  await expect(page.getByText("Worker stalled", { exact: true })).toBeVisible();
  await expect(page.getByRole("status", { name: /notes\.txt/ })).toBeVisible();
  await page.evaluate(() => {
    const bridge = window as unknown as { dispatchFixture: (event: string, seq: number, fields: object) => void };
    bridge.dispatchFixture("finished", 3, { partial: false, stop_reason: "finish", summary: "Done",
      suggestions: [{ label: "Review notes", prompt: "Review the notes." }] });
  });
  await page.getByRole("button", { name: "Review notes" }).click();
  await expect(page.getByRole("textbox", { name: "Message", exact: true })).toHaveValue("Review the notes.");
});
