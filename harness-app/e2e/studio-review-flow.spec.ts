import { expect, test } from "@playwright/test";

// A real Git-style rename with context and a changed line. Deliberately keep all
// paths and reviewer text local: the browser file input handles this fixture.
const rename = [
  "diff --git a/old.md b/new.md", "similarity index 75%", "rename from old.md", "rename to new.md",
  "--- a/old.md", "+++ b/new.md", "@@ -1,2 +1,2 @@", " Shared", "-Draft", "+Ready", "",
].join("\n");

test("keeps both sides of a rename review independent through layout changes and first submission", async ({ page }, info) => {
  const failures:string[]=[]; page.on("pageerror",error=>failures.push(error.message));
  await page.goto("/");
  await page.getByRole("button",{name:"Diff (0)",exact:true}).click();
  const panel=page.getByRole("tabpanel",{name:"Diff",exact:true});
  const picked=page.waitForEvent("filechooser");
  await panel.getByRole("button",{name:"Open patch",exact:true}).click();
  await (await picked).setFiles({name:"move.patch",mimeType:"text/plain",buffer:Buffer.from(rename,"utf8")});
  await expect(panel.getByText("Renamed",{exact:true})).toBeVisible();
  await expect(panel.getByRole("button",{name:/^Apply selected/})).toBeDisabled();
  await panel.getByRole("button",{name:"Split",exact:true}).click();
  await panel.getByRole("button",{name:"old.md:2 · before · Draft",exact:true}).click();
  await panel.getByRole("textbox",{name:"Comment on old.md:2",exact:true}).fill("Check original wording");
  await panel.getByRole("button",{name:"new.md:2 · after · Ready",exact:true}).click();
  await panel.getByRole("textbox",{name:"Comment on new.md:2",exact:true}).fill("Keep final wording");
  await panel.getByRole("button",{name:"Unified",exact:true}).click();
  await expect(panel.getByRole("textbox",{name:"Comment on new.md:2",exact:true})).toHaveValue("Keep final wording");
  await page.getByRole("button",{name:"Hide inspector",exact:true}).click();
  await page.getByRole("button",{name:"Diff (1)",exact:true}).click();
  await expect(panel.getByRole("textbox",{name:"Comment on new.md:2",exact:true})).toHaveValue("Keep final wording");
  await panel.getByRole("button",{name:"Add comment",exact:true}).click();
  await expect(page.getByRole("log")).toContainText("new.md:2 — Keep final wording");
  await panel.getByRole("button",{name:"old.md:2 · before · Draft",exact:true}).click();
  await expect(panel.getByRole("textbox",{name:"Comment on old.md:2",exact:true})).toHaveValue("Check original wording");
  await page.screenshot({path:info.outputPath("renamed-file-review.png")});
  await panel.getByRole("button",{name:"Add comment",exact:true}).click();
  await expect(page.getByRole("log")).toContainText("old.md:2 — Check original wording");
  await expect(page.getByRole("log")).toContainText("new.md:2 — Keep final wording");
  await expect(panel.getByRole("checkbox",{name:"Select new.md",exact:true})).toBeDisabled();
  expect(failures).toEqual([]);
});
