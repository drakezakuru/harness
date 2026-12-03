import { expect, test } from "@playwright/test";

test("downloads exactly the current transcript as UTF-8 in the isolated browser", async ({ page }) => {
  await page.goto("/");
  const actions = page.getByLabel("Local actions", { exact: true });
  const save = page.getByRole("button", { name: "Save transcript (.txt)", exact: true });
  const input = page.getByRole("textbox", { name: "Message", exact: true });
  await actions.click(); await expect(save).toHaveCount(0); await actions.press("Escape");
  await input.fill("Another local thread"); await input.press("Enter");
  await page.keyboard.press("Control+n");
  const authored = "CON / Разбор\n\n```ts\n  const 値 = '<b>';  \n\treturn 値;\n```";
  await input.fill(authored); await input.press("Enter");
  await expect(page.getByRole("log")).toContainText("No agent was started.");
  await input.fill("unsent — this must stay private");
  const title = await page.getByRole("heading", { level: 1 }).innerText();
  const expected = [
    `Transcript: ${title}`, `You:\n${authored}`, "Activity (Studio):\nNote added to this thread.",
    "Assistant (Studio):\nComment saved in this thread. Open **Diff** and select a line to add a more precise note. No agent was started.",
  ].join("\n\n") + "\n";

  await actions.click();
  const pending = page.waitForEvent("download"); await save.click(); const download = await pending;
  expect(download.suggestedFilename()).toMatch(/^transcript-CON-Разбор[\p{L}\p{M}\p{N}-]*\.txt$/u);
  const stream = await download.createReadStream(); expect(stream).not.toBeNull();
  const chunks: Buffer[] = [];
  for await (const chunk of stream!) chunks.push(Buffer.from(chunk));
  expect(Buffer.concat(chunks).equals(Buffer.from(expected, "utf8")), "actual downloaded bytes including code, Unicode, line breaks and EOF").toBe(true);
  expect(await download.failure()).toBeNull();
  await expect(input).toHaveValue("unsent — this must stay private");
  await expect(actions).toBeFocused();
  await page.reload(); await actions.click(); await expect(save).toHaveCount(0);
});

test("a stalled clipboard can't block manual export or overwrite its selection with a late reply", async ({ page }) => {
  // Isolate both browser APIs; never read or write the machine's clipboard.
  await page.addInitScript(() => {
    URL.createObjectURL = () => { throw new Error("No download available in this fixture"); };
    Object.defineProperty(navigator, "clipboard", { value: {
      writeText: () => new Promise<void>(resolve => window.addEventListener("test:clipboard-ready", () => resolve(), { once: true })),
    } });
  });
  await page.goto("/");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  await editor.fill("A submitted note"); await editor.press("Enter");
  await editor.fill("Not part of the export");
  const actions = page.getByLabel("Local actions", { exact: true });
  await actions.click(); await page.getByRole("button", { name: "Save transcript (.txt)", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Current transcript" });
  await dialog.getByRole("button", { name: "Copy transcript", exact: true }).click();
  await dialog.getByRole("button", { name: "Select text manually", exact: true }).click();
  const manual = dialog.getByRole("textbox", { name: "Transcript text" });
  await expect(manual).toBeFocused();
  await expect(manual).toHaveValue(/You:\nA submitted note/);
  await page.evaluate(() => window.dispatchEvent(new Event("test:clipboard-ready")));
  await expect(manual).toBeFocused();
  const selected = await manual.evaluate((el: HTMLTextAreaElement) => el.value.slice(el.selectionStart, el.selectionEnd));
  expect(selected).toBe(await manual.inputValue()); expect(selected).not.toContain("Not part of the export");
  await manual.press("Escape"); await expect(actions).toBeFocused(); await expect(editor).toHaveValue("Not part of the export");
});

for (const host of ["Tauri", "Electron"] as const) {
  test(`${host} renderer offers manual copy without a download on a compact screen`, async ({ page }) => {
    await page.setViewportSize({ width: 800, height: 500 });
    await page.addInitScript(host => {
      const rpc = async (request: { type: string }) => {
        if (request.type === "folder.list") return { ok: true, data: [] };
        if (request.type === "app.info") return { ok: true, data: { platform: "test", operations: [] } };
        throw new Error("Unexpected native operation");
      };
      // Feed each production renderer bootstrap its normal bridge, with only inert metadata doubles.
      // Per Phase 3b N6 (`withGlobalTauri: false`), Tauri init-bridge injects `window.harnessDesktop`.
      if (host === "Electron" || host === "Tauri") {
        Object.defineProperty(window, "harnessDesktop", { value: { rpc, onEvent: () => () => {} } });
      }
      Object.defineProperty(navigator, "clipboard", { value: undefined });
    }, host);
    let downloads = 0; page.on("download", () => downloads++);
    await page.goto("/");
    const input = page.getByRole("textbox", { name: "Message" }), actions = page.getByLabel("Local actions");
    await input.fill("Review this change"); await input.press("Enter");
    await actions.click();
    const save = page.getByRole("button", { name: "Save transcript (.txt)" });
    await expect(save).toBeInViewport({ ratio: 1 });
    await save.click();
    const dialog = page.getByRole("dialog", { name: "Current transcript" });
    await expect(dialog).toContainText("available in the browser");
    await dialog.getByRole("button", { name: "Copy transcript" }).click();
    const manual = dialog.getByRole("textbox", { name: "Transcript text" });
    await expect(manual).toBeFocused(); await expect(manual).toHaveValue(/You:\nReview this change/);
    expect(await manual.evaluate((el: HTMLTextAreaElement) => el.readOnly && el.selectionStart === 0 && el.selectionEnd === el.value.length)).toBe(true);
    await expect(dialog.getByRole("button", { name: "Close" })).toBeInViewport({ ratio: 1 });
    await manual.press("Escape"); await expect(dialog).toHaveCount(0); await expect(actions).toBeFocused();
    expect(downloads).toBe(0);
  });
}
