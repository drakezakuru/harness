// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import App from "../../src/renderer/App";
import type { RpcRequest, RpcResponse } from "../../src/shared/ipc";

afterEach(cleanup);

it("opens the desktop without starting remote jobs, subscribing to a swarm or loading its catalog", async () => {
  const calls: string[] = [];
  const desktop = {
    async rpc(request: RpcRequest): Promise<RpcResponse> {
      calls.push(request.type === "invoke" ? request.op : request.type);
      if (request.type === "app.info") return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [], cli: "harness" } };
      if (request.type === "folder.list") return { ok: true, data: [] };
      throw new Error("Not a local metadata operation");
    },
    onEvent() { calls.push("event subscription"); return () => {}; },
  };
  render(<App desktop={desktop} />);
  await waitFor(() => expect(calls).toContain("folder.list"));
  expect([...new Set(calls)].sort()).toEqual(["app.info", "folder.list", "presets.list"]);
});

it("takes a staged file from the real Diff tab through the inline permission card to Apply and Rollback", async () => {
  const id="00000000-0000-4000-8000-000000000001";
  const writes:RpcRequest[]=[];
  const desktop={async rpc(r:RpcRequest):Promise<RpcResponse>{
    if(r.type==="app.info") return {ok:true,data:{version:"1",platform:"linux",profile:"missing",operations:[],cli:"harness"}};
    if(r.type==="folder.list") return {ok:true,data:[{id,name:"Fixture"}]};
    if(r.type!=="invoke") throw new Error("unexpected RPC");
    if(r.op==="sync.apply"||r.op==="sync.rollback") writes.push(r);
    const fields=r.op==="sync.diff"?{entries:[{path:"readme.txt",status:"modified",unified_diff:"@@ -1 +1 @@\n-old\n+new\n"},{path:"conflict.txt",status:"conflict"}]}:r.op==="sync.apply"?{status:"complete",applied:["readme.txt"],rollback_id:"undo-1",errors:[]}:{status:"rolled_back",applied:["readme.txt"],errors:[]};
    return {ok:true,data:{ok:true,frames:[{type:r.op,staging_id:"stage-a",...fields}]}};
  },onEvent(){throw new Error("no subscription expected");}};
  render(<App desktop={desktop}/>);
  await screen.findByRole("button",{name:"Fixture"});
  fireEvent.click(screen.getByRole("button",{name:"Task menu"}));
  fireEvent.click(screen.getByRole("button",{name:"View change preview"}));
  fireEvent.change(await screen.findByRole("textbox",{name:"Staging ID"}),{target:{value:"stage-a"}});
  fireEvent.click(screen.getByRole("button",{name:"Read staging"}));
  fireEvent.click(await screen.findByRole("checkbox",{name:"Select readme.txt"}));
  expect((screen.getByRole("checkbox",{name:"Select conflict.txt"}) as HTMLInputElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole("button",{name:/Apply selected/}));
  const prompt=await screen.findByRole("group",{name:"Apply changes to local files?"});
  expect(writes).toEqual([]);
  expect(within(prompt).getByText(/readme\.txt/)).toBeTruthy();
  fireEvent.click(within(prompt).getByRole("button",{name:/Allow/}));
  await waitFor(()=>expect(writes).toEqual([{type:"invoke",op:"sync.apply",folderId:id,params:{stagingId:"stage-a",files:["readme.txt"]}}]));
  fireEvent.click(await screen.findByRole("button",{name:"Rollback"}));
  const rollback=await screen.findByRole("group",{name:"Restore local files?"});
  fireEvent.click(within(rollback).getByRole("button",{name:/Allow/}));
  await waitFor(()=>expect(writes[1]).toEqual({type:"invoke",op:"sync.rollback",folderId:id,params:{stagingId:"stage-a",rollbackId:"undo-1"}}));
});

it("loads the interactive studio in a browser without installing a fake native bridge", () => {
  const view = render(<App />);
  expect(view.queryByRole("textbox")).not.toBeNull();
  expect(window.harnessDesktop).toBeUndefined();
});
