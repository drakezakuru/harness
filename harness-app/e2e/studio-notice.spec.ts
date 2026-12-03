import { test, expect } from "@playwright/test";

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
