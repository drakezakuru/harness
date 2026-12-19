// @vitest-environment jsdom
import {cleanup, fireEvent, render, screen, within} from "@testing-library/react";
import {afterEach, expect, it} from "vitest";
import App from "../../src/renderer/App";
import type {RpcRequest,RpcResponse} from "../../src/shared/ipc";

afterEach(()=>{cleanup();localStorage.clear();});
it("shows a real provider's picker error in the settings dialog, not in a toast behind it; cancellation is not an error",async()=>{
  let attempts=0;
  const desktop={async rpc(r:RpcRequest):Promise<RpcResponse>{
    if(r.type==="app.info") return {ok:true,data:{version:"1",platform:"linux",profile:"missing",operations:[]}};
    if(r.type==="folder.list") return {ok:true,data:[]};
    if(r.type==="folder.choose") {
      if(++attempts===1) return {ok:false,error:{category:"unavailable",code:"dialog",message:"Native picker not available",exitCode:null}};
      return {ok:true,data:null};
    }
    throw new Error("unexpected operation");
  },onEvent(){return ()=>{};}};
  render(<App desktop={desktop}/>);
  fireEvent.click(screen.getByRole("button",{name:"Settings"}));
  const dialog=within(await screen.findByRole("dialog",{name:"Settings"}));
  fireEvent.click(dialog.getByRole("tab",{name:"General & appearance"}));
  fireEvent.click(dialog.getByRole("button",{name:"Choose folder"}));
  expect((await dialog.findByRole("alert")).textContent).toContain("Native picker not available");
  fireEvent.click(dialog.getByRole("button",{name:"Choose folder"}));
  await dialog.findByRole("button",{name:"Choose folder"});
  expect(dialog.queryByRole("alert")).toBeNull();
  // 0.1.4.6: the settings window closes with «Back to work» (the shell keeps the dialog's own name).
  fireEvent.click(dialog.getByRole("button",{name:"Back to work"}));
  expect(screen.queryByText("Native picker not available")).toBeNull();
});
