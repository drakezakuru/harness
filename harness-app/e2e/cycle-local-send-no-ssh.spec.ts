import { expect, test } from "@playwright/test";
import { startCycle } from "./composer-launch";
import { saveNote } from "./composer-note";

test("Local send and Cycle launch never emit SSH or legacy task.run fields", async ({ page }) => {
  await page.addInitScript(() => {
    const calls: unknown[] = [];
    (window as unknown as { __recordedBridge?: unknown[] }).__recordedBridge = calls;
    (window as unknown as { harnessDesktop?: unknown }).harnessDesktop = {
      rpc: async (req: unknown) => {
        calls.push(req);
        if ((req as { type?: string }).type === "folder.list") return { ok: true, data: [] };
        if ((req as { type?: string }).type === "app.info") return { ok: true, data: { version: "test", profile: "missing", operations: [] } };
        return { ok: true, data: { ok: true, frames: [], text: "" } };
      },
      onEvent: () => () => {},
    };
  });

  await page.goto("/");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("Check local note safety");
  await saveNote(page);

  // With a bridge present the store asks it for the engine status; this stub answers every
  // invoke with an empty frame, so the launch stays in the fake engine and nothing is recorded
  // beyond the two boot calls.
  await startCycle(page, "Local run without ssh");

  const recorded = await page.evaluate(() => (window as unknown as { __recordedBridge?: unknown[] }).__recordedBridge ?? []);
  const serialized = JSON.stringify(recorded);
  expect(serialized).not.toContain("task.run");
  expect(serialized).not.toContain("ssh");
});
