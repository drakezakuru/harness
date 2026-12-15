import {expect, test} from "@playwright/test";
import { saveNote } from "./composer-note";

test("keeps proposal edits and keyboard focus across the first message, and warns only until Cancel", async ({ page }) => {
  await page.goto("/");
  const editor = page.getByRole("textbox", { name: "Message", exact: true });
  const goal = page.getByRole("textbox", { name: "Objective" });
  const minutes = page.getByRole("spinbutton", { name: "Duration (min)" });
  await editor.fill("work 1 hour: Review labels"); await editor.press("Enter");
  await goal.fill("Inspect edited form"); await minutes.fill("17");
  await saveNote(page, "A real local thread");
  await expect(page.getByRole("log")).toContainText("A real local thread");
  await expect(editor).toBeFocused(); await expect(goal).toHaveValue("Inspect edited form");
  const newThread = page.getByRole("button", { name: /^New thread/ });
  await newThread.click(); await expect(newThread).toBeFocused(); await expect(page.getByRole("log")).toHaveCount(0);
  const prompts: string[] = [];
  page.on("dialog", async d => { prompts.push(d.type()); await d.dismiss(); });
  await page.reload({ waitUntil: "commit", timeout: 1500 }).catch(() => {});
  expect(prompts).toEqual(["beforeunload"]);
  await expect(goal).toHaveValue("Inspect edited form"); await expect(minutes).toHaveValue("17");
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await page.reload();
  await expect(goal).toHaveCount(0); expect(prompts).toEqual(["beforeunload"]);
  expect(await page.evaluate(() => sessionStorage.getItem("harness.studio.quality-session.v1"))).toBeNull();
});

test("asks before reloading a dirty composer, keeps text on Stay, and reloads freely once cleared", async ({ page }) => {
  await page.goto("/");
  const editor=page.getByRole("textbox",{name:"Message",exact:true});
  await editor.click();
  await editor.fill("Not ready to lose this text");
  const prompts:string[]=[];
  page.on("dialog",async dialog=>{prompts.push(dialog.type());await dialog.dismiss();});
  // The user dismisses the browser's own Leave prompt. No app dialog or persisted draft.
  await page.reload({waitUntil:"commit",timeout:1500}).catch(()=>{});
  expect(prompts).toEqual(["beforeunload"]);
  await expect(editor).toHaveValue("Not ready to lose this text");
  await editor.fill("");
  await page.reload();
  await expect(editor).toHaveValue("");
  expect(prompts).toEqual(["beforeunload"]);
});
