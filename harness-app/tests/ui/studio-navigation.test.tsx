// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it } from "vitest";
import type { FolderDto, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { StudioProvider, useStudio } from "../../src/renderer/studio";

const a = {id:"00000000-0000-4000-8000-000000000001",name:"A"};
const b = {id:"00000000-0000-4000-8000-000000000002",name:"B"};
afterEach(() => { cleanup(); localStorage.clear(); });
function deferred<T>() {
  let finish!: (result:T) => void;
  const result = new Promise<T>(resolve => { finish = resolve; });
  return { result, finish };
}
function mount(choose = async ():Promise<FolderDto|null> => null, list = async () => [a,b]) {
  const calls: RpcRequest[] = [];
  const desktop = {async rpc(request: RpcRequest):Promise<RpcResponse> {
    calls.push(request);
    switch(request.type) {
      case "app.info": return {ok:true,data:{version:"1",platform:"linux",profile:"missing",operations:[],cli:"harness"}};
      case "folder.list": return {ok:true,data:await list()};
      case "folder.choose": return {ok:true,data:await choose()};
      case "folder.forget": return {ok:true,data:true};
      default: throw new Error("Unexpected operation");
    }
  },onEvent(){throw new Error("not needed for navigation");}};
  const view=renderHook(useStudio,{wrapper:({children}:{children:ReactNode})=><StudioProvider desktop={desktop}>{children}</StudioProvider>});
  return {...view,calls};
}

it("restores the correct project and its draft when navigating between two empty conversations",async()=>{
  const {result}=mount(); await waitFor(()=>expect(result.current.folderId).toBe(a.id));
  act(()=>result.current.setDraft("draft for A"));
  act(()=>result.current.selectFolder(b.id)); act(()=>result.current.setDraft("draft for B"));
  expect(result.current.canBack).toBe(true);
  act(()=>result.current.goBack());
  expect([result.current.folderId,result.current.draft]).toEqual([a.id,"draft for A"]);
  act(()=>result.current.goForward());
  expect([result.current.folderId,result.current.draft]).toEqual([b.id,"draft for B"]);
  act(()=>result.current.submit("thread B", "composer")); const thread=result.current.thread!.id;
  act(()=>result.current.goBack()); act(()=>result.current.goBack()); expect(result.current.folderId).toBe(a.id);
  act(()=>result.current.selectThread(thread)); expect(result.current.folderId).toBe(b.id);
  expect(result.current.canForward).toBe(false);
});

it("does not switch the workspace behind a draft or a local review when folder.list finishes late",async()=>{
  const pending=deferred<FolderDto[]>(); const {result}=mount(undefined,()=>pending.result);
  act(()=>result.current.setDraft("before metadata"));
  act(()=>result.current.importPatch("--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n","pending.patch"));
  await act(async()=>pending.finish([a]));
  expect(result.current.folders).toContainEqual(a);
  expect([result.current.folderId,result.current.draft,result.current.diffOrigin]).toEqual([null,"before metadata","patch"]);
});

it("advances the review identity only when replacing a source, not when hiding the same diff",async()=>{
  const {result}=mount(); await waitFor(()=>expect(result.current.folderId).toBe(a.id));
  const text="--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n";
  act(()=>result.current.importPatch(text,"first.patch")); const epoch=result.current.reviewEpoch;
  act(()=>result.current.hidePane()); act(()=>result.current.openTab("diff"));
  expect(result.current.reviewEpoch).toBe(epoch);
  act(()=>result.current.importPatch("invalid","bad.diff")); expect(result.current.reviewEpoch).toBe(epoch);
  act(()=>result.current.importPatch(text,"new.patch")); expect(result.current.reviewEpoch).toBeGreaterThan(epoch);
});

it("coalesces native folder dialogs and applies the result against the latest visible project",async()=>{
  const pending=deferred<FolderDto|null>(); const {result,calls}=mount(()=>pending.result);
  await waitFor(()=>expect(result.current.folderId).toBe(a.id));
  let one!:Promise<void>, two!:Promise<void>;
  act(()=>{one=result.current.chooseFolder();two=result.current.chooseFolder()});
  expect(calls.filter(r=>r.type==="folder.choose")).toHaveLength(1);
  act(()=>result.current.selectFolder(b.id));
  await act(async()=>{pending.finish(a);await Promise.all([one,two]);});
  expect(result.current.folderId).toBe(a.id);
  act(()=>result.current.goBack()); expect(result.current.folderId).toBe(b.id);
});

it("ignores a late click from a dismissed confirmation, leaving the newer request untouched",async()=>{
  const {result,calls}=mount(); await waitFor(()=>expect(result.current.folderId).toBe(a.id));
  act(()=>result.current.forgetFolder(a.id));
  const staleDecision=result.current.resolveApproval;
  act(()=>staleDecision(false));
  act(()=>result.current.forgetFolder(b.id)); const currentId=result.current.approval?.id;
  await act(async()=>staleDecision(true));
  expect(calls.filter(r=>r.type==="folder.forget")).toHaveLength(0);
  expect(result.current.approval?.id).toBe(currentId);
  await act(async()=>result.current.resolveApproval(true));
  expect(calls.filter(r=>r.type==="folder.forget")).toEqual([{type:"folder.forget",folderId:b.id}]);
});
