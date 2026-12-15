import { expect, test } from "@playwright/test";
import { saveNote } from "./composer-note";

test("Local send and Cycle launch never emit SSH or legacy task.run fields", async ({ page }) => {
  await page.addInitScript(() => {
    const calls: unknown[] = [];
    (window as unknown as { __recordedBridge?: unknown[] }).__recordedBridge = calls;
    (window as unknown as { harnessDesktop?: unknown }).harnessDesktop = {
      invoke: async (req: unknown) => {
        calls.push(req);
        return { ok: true, id: "mock", result: {} };
      },
      events: () => () => {},
    };
  });

  await page.goto("/");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("Check local note safety");
  await saveNote(page);

  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  await page.getByLabel("Goal").fill("Local run without ssh");
  await page.getByRole("button", { name: "Start", exact: true }).click();

  const recorded = await page.evaluate(() => (window as unknown as { __recordedBridge?: unknown[] }).__recordedBridge ?? []);
  const serialized = JSON.stringify(recorded);
  expect(serialized).not.toContain("task.run");
  expect(serialized).not.toContain("ssh");
});
