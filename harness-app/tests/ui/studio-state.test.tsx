// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { StudioProvider, useStudio } from "../../src/renderer/studio";
import type { RpcRequest, RpcResponse } from "../../src/shared/ipc";

beforeEach(() => localStorage.clear());
afterEach(() => { cleanup(); vi.useRealTimers(); });
const folder = { id: "00000000-0000-4000-8000-000000000001", name: "Пример" };
const files = [{path: "a.ts", status: "modified"}, {path: "both.ts", status: "conflict"}, {path: "untouched.ts", status: "local_only"}];
function setup(native = true, intercept?: (request:RpcRequest) => Promise<RpcResponse> | undefined) {
  const calls: RpcRequest[] = [];
  const desktop = { async rpc(request: RpcRequest): Promise<RpcResponse> {
    calls.push(request);
    const intercepted = intercept?.(request);
    if (intercepted) return intercepted;
    if (request.type === "folder.forget") return {ok:true,data:true};
    if (request.type === "folder.list") return {ok:true,data:[folder]};
    if (request.type === "app.info") return {ok:true,data:{version:"1",platform:"linux",profile:"missing",operations:[]}};
    if (request.type === "invoke") {
      const frame = request.op === "sync.preview" ? {files:["README.md"]} : request.op === "sync.diff" ? {entries:files, staging_id:"stage-a"} : request.op === "sync.apply" ? {status:"complete", staging_id:"stage-a", applied:["a.ts"], rollback_id:"undo-1", errors:[]} : {status:"rolled_back", staging_id:"stage-a", applied:["a.ts"], errors:[]};
      return {ok:true,data:{ok:true,op:request.op,exitCode:0,frames:[{type:request.op,...frame}],text:""}};
    }
    throw new Error("unexpected operation");
  }, onEvent() { throw new Error("not needed in local studio"); } };
  return { calls, ...renderHook(useStudio, {wrapper: ({children}: {children:ReactNode}) => <StudioProvider desktop={native ? desktop : undefined}>{children}</StudioProvider>}) };
}
it("only applies reviewed, non-conflicting files once; rolls back only after a second explicit decision", async () => {
  const {result,calls} = setup();
  await waitFor(() => expect(result.current.folderId).toBe(folder.id));
  act(() => result.current.setStagingId("stage-a"));
  await act(() => result.current.readStaging());
  act(() => result.current.requestApply(["a.ts","both.ts","untouched.ts","unknown.ts"]));
  expect(result.current.approval?.detail).toContain("a.ts");
  expect(calls.filter(r => r.type === "invoke" && r.op === "sync.apply")).toHaveLength(0);
  await act(async () => { result.current.resolveApproval(true); result.current.resolveApproval(true); });
  expect(calls.filter(r => r.type === "invoke" && r.op === "sync.apply")).toEqual([{type:"invoke",op:"sync.apply",params:{stagingId:"stage-a",files:["a.ts"]},folderId:folder.id}]);
  expect(result.current.rollbackId).toBe("undo-1");
  act(() => result.current.requestRollback());
  act(() => result.current.resolveApproval(false));
  expect(calls.some(r => r.type === "invoke" && r.op === "sync.rollback")).toBe(false);
  act(() => result.current.requestRollback());
  await act(async () => { result.current.resolveApproval(true); });
  expect(calls).toContainEqual({type:"invoke",op:"sync.rollback",params:{stagingId:"stage-a",rollbackId:"undo-1"},folderId:folder.id});
});
it("shows real offline preview files without granting Apply; changing staging invalidates a pending approval", async () => {
  const {result,calls} = setup();
  await waitFor(() => expect(result.current.folderId).toBe(folder.id));
  await act(() => result.current.preview());
  expect(result.current.diffs.map(row => row.path)).toEqual(["README.md"]);
  act(() => result.current.requestApply(["README.md"]));
  expect(result.current.approval).toBeNull();
  act(() => result.current.setStagingId("stage-a"));
  await act(() => result.current.readStaging());
  act(() => result.current.requestApply(["a.ts"]));
  act(() => result.current.setStagingId("other"));
  act(() => result.current.resolveApproval(true));
  expect(calls.some(r => r.type === "invoke" && r.op === "sync.apply")).toBe(false);
});
it("keeps local follow-ups in one thread, stops it, supports history, and never runs or sends to a server", async () => {
  const {result,calls} = setup();
  await waitFor(() => expect(result.current.folderId).toBe(folder.id));
  act(() => result.current.submit("Проверяю пример"));
  const id = result.current.thread!.id;
  act(() => result.current.submit("Сначала тесты"));
  expect(result.current.threads).toHaveLength(1);
  expect(result.current.thread!.messages.filter(m => m.role === "user").map(m => m.text)).toEqual(["Проверяю пример", "Сначала тесты"]);
  act(() => result.current.stop());
  expect(result.current.thread!.running).toBe(false);
  act(() => result.current.pinThread(id));
  act(() => result.current.newThread());
  expect(result.current.thread).toBeNull();
  act(() => result.current.goBack());
  expect(result.current.thread?.id).toBe(id);
  expect(result.current.pinned).toContain(id);
  expect(calls.map(c => c.type).sort()).toEqual(["app.info","folder.list"]);
});
it("requires a fresh review if selected staging content changed after it was shown", async () => {
  let reads=0;
  const {result,calls}=setup(true,r=>r.type==="invoke" && r.op==="sync.diff" ? Promise.resolve({ok:true,data:{ok:true,frames:[{type:"sync.diff",staging_id:"stage-a",entries:[{path:"image.png",status:"modified",local_sha256:"1".repeat(64),remote_sha256:(++reads===1?"2":"3").repeat(64)}]}]}}) : undefined);
  await waitFor(()=>expect(result.current.folderId).toBe(folder.id));
  act(()=>result.current.setStagingId("stage-a")); await act(()=>result.current.readStaging());
  act(()=>result.current.requestApply(["image.png"])); await act(async()=>result.current.resolveApproval(true));
  expect(calls.some(r=>r.type==="invoke" && r.op==="sync.apply")).toBe(false);
  expect(result.current.notice).toMatch(/diff changed/i);
  expect(result.current.approval).toBeNull();
});
it("retains each folder/staging rollback receipt across delayed writes and navigation", async () => {
  let complete!: (v:RpcResponse)=>void;
  const {result} = setup(true, r=>r.type === "invoke" && r.op === "sync.apply" ? new Promise(res=>{complete=res;}) : undefined);
  await waitFor(()=>expect(result.current.folderId).toBe(folder.id));
  act(()=>result.current.setStagingId("stage-a")); await act(()=>result.current.readStaging());
  act(()=>result.current.requestApply(["a.ts"])); await act(async()=>result.current.resolveApproval(true));
  await act(()=>result.current.readStaging());
  act(()=>result.current.setStagingId("stage-b"));
  await act(async()=>complete({ok:true,data:{ok:true,frames:[{type:"sync.apply",staging_id:"stage-a",status:"complete",applied:["a.ts"],rollback_id:"undo-delayed",errors:[]}]}}));
  expect(result.current.rollbackId).toBeNull();
  act(()=>result.current.setStagingId("stage-a")); await act(()=>result.current.readStaging());
  expect(result.current.rollbackId).toBe("undo-delayed");
});
it("restores drafts when navigating and never reactivates an unbound folder from history", async () => {
  const {result}=setup(); await waitFor(()=>expect(result.current.folderId).toBe(folder.id));
  act(()=>result.current.submit("one")); const id=result.current.thread!.id;
  act(()=>result.current.setDraft("unsubmitted")); act(()=>result.current.selectThread(id));
  expect(result.current.draft).toBe("unsubmitted");
  act(()=>result.current.newThread()); act(()=>result.current.goBack()); expect(result.current.draft).toBe("unsubmitted");
  act(()=>result.current.forgetFolder(folder.id)); await act(async()=>result.current.resolveApproval(true));
  act(()=>result.current.selectThread(id)); expect(result.current.folderId).toBeNull();
});
it("an unbind response for A does not unset a newly selected B", async () => {
  const other={id:"00000000-0000-4000-8000-000000000002",name:"B"}; let finish!: (v:RpcResponse)=>void;
  const {result}=setup(true, r=>r.type==="folder.list"?Promise.resolve({ok:true,data:[folder,other]}):r.type==="folder.forget"?new Promise(res=>{finish=res;}):undefined);
  await waitFor(()=>expect(result.current.folderId).toBe(folder.id));
  act(()=>result.current.forgetFolder(folder.id)); await act(async()=>result.current.resolveApproval(true));
  act(()=>result.current.selectFolder(other.id)); await act(async()=>finish({ok:true,data:true}));
  expect(result.current.folderId).toBe(other.id);
});
it("preserves attributed participants after annotating a sample and stopping the local note", () => {
  const {result} = setup(false);
  act(() => result.current.openExample());
  act(() => result.current.submit("docs/welcome.md:2 — Уточнить формулировку"));
  expect(result.current.thread?.agents).toEqual([{name:"Design",status:"done"},{name:"Review",status:"done"},{name:"Studio",status:"running"}]);
  act(() => result.current.stop());
  expect(result.current.thread?.agents.find(a => a.name === "Review")?.status).toBe("done");
  expect(result.current.thread?.agents.find(a => a.name === "Studio")?.status).toBe("stopped");
});
it("imports a patch for reading, rejects malformed input and never offers to apply it", () => {
  const {result} = setup(false);
  const patch = "--- a/notes.md\n+++ b/notes.md\n@@ -1 +1 @@\n-old\n+new\n";
  act(() => result.current.importPatch(patch,"review.patch"));
  expect(result.current.diffs[0]).toMatchObject({path:"notes.md",status:"modified"});
  expect(result.current.diffs[0]?.unified_diff).toContain("+new");
  act(() => result.current.requestApply(["notes.md"]));
  expect(result.current.approval).toBeNull();
  act(() => result.current.importPatch("not a patch","bad.patch"));
  expect(result.current.notice).toBeTruthy();
  expect(result.current.diffs[0]?.path).toBe("notes.md");
});
