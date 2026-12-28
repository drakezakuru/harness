// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it } from "vitest";
import { LanguageProvider, useI18n } from "../../src/renderer/i18n";
import { StudioProvider, useStudio } from "../../src/renderer/studio";
import { bridgeError, type CliFrame, type InvokeResult, type RpcRequest, type RpcResponse } from "../../src/shared/ipc";

const folder = {id:"00000000-0000-4000-8000-000000000001", name:"Local-папка"};
const stage = "stage-a", id = "apply-recovery-17", path = "Каталог/notes.EN.md";
const row = {path, status:"modified", local_mode:0o644, remote_mode:0o644};
const patch = `--- a/${path}\n+++ b/${path}\n@@ -1 +1 @@\n-old\n+new\n`;
type Invoke = Extract<RpcRequest, {type:"invoke"}>;
function reply(op:string, frame:CliFrame, override:Partial<InvokeResult> = {}): RpcResponse {
  return {ok:true, data:{ok:true, op, frames:[{type:op, staging_id:stage, ...frame}], exitCode:0, text:"", ...override} satisfies InvokeResult};
}
function deferred<T>() {
  let resolve!: (value:T) => void, reject!: (reason:unknown) => void;
  const promise = new Promise<T>((res,rej) => { resolve=res; reject=rej; });
  return {promise,resolve,reject};
}
const fullApply = {status:"complete", applied:[path], errors:[], rollback_id:id};
const fullRollback = {status:"rolled_back", applied:[path], errors:[]};
beforeEach(() => localStorage.clear());
afterEach(cleanup);
function setup(intercept?: (r:Invoke) => RpcResponse | Promise<RpcResponse> | undefined, bound = true) {
  const calls: Invoke[] = [];
  const desktop = {
    async rpc(r: RpcRequest): Promise<RpcResponse> {
      if (r.type === "folder.list") return {ok:true, data:bound ? [folder] : []};
      if (r.type === "app.info") return {ok:true, data:{version:"test",platform:"linux",profile:"missing",operations:[],cli:"harness"}};
      if (r.type !== "invoke") throw new Error(`Unexpected RPC: ${r.type}`);
      calls.push(r);
      const result = intercept?.(r); if (result) return result;
      if (r.op === "sync.diff") return reply(r.op, {staging_id:r.params?.stagingId, entries:[row]});
      if (r.op === "sync.apply") return reply(r.op, fullApply);
      if (r.op === "sync.rollback") return reply(r.op, fullRollback);
      throw new Error(`Unexpected operation: ${r.op}`);
    },
    onEvent() { throw new Error("No subscriptions in a local review"); },
  };
  const {result} = renderHook(() => ({...useStudio(), ...useI18n()}), {wrapper: ({children}: {children:ReactNode}) => <LanguageProvider><StudioProvider desktop={desktop}>{children}</StudioProvider></LanguageProvider>});
  return { result, calls,
    async stage() {
      await waitFor(() => expect(result.current.folderId).toBe(folder.id));
      act(() => result.current.setStagingId(stage)); await act(() => result.current.readStaging());
    },
    async apply() { act(() => result.current.requestApply([path])); await act(async () => result.current.resolveApproval(true)); },
    async rollback() { act(() => result.current.requestRollback()); await act(async () => result.current.resolveApproval(true)); },
  };
}

it("keeps only the newest preview when older native work finishes last", async () => {
  const older = deferred<RpcResponse>(), newer = deferred<RpcResponse>();
  let previews = 0;
  const h = setup(r => r.op === "sync.preview" ? (++previews === 1 ? older.promise : newer.promise) : undefined);
  await waitFor(() => expect(h.result.current.folderId).toBe(folder.id));
  let finishA!: Promise<void>, finishB!: Promise<void>;
  act(() => { finishA = h.result.current.preview(); });
  const epochA = h.result.current.reviewEpoch;
  act(() => { finishB = h.result.current.preview(); });
  const epochB = h.result.current.reviewEpoch;
  expect(epochB).toBeGreaterThan(epochA);
  await act(async () => { newer.resolve(reply("sync.preview", {files:["newer.ts"]})); await finishB; });
  expect(h.result.current.diffs).toEqual([{path:"newer.ts",status:"candidate"}]);
  expect(h.result.current.diffOrigin).toBe("preview");
  expect(h.result.current.reviewEpoch).toBe(epochB);
  act(() => h.result.current.announce({en:"Newer preview ready",ru:"Новый предпросмотр готов"}));
  act(() => h.result.current.setLanguage("ru"));
  expect(h.result.current.notice).toBe("Новый предпросмотр готов");
  const tab = h.result.current.tab;
  await act(async () => { older.resolve(reply("sync.preview", {files:["older.ts"]})); await finishA; });
  expect(h.result.current.diffs).toEqual([{path:"newer.ts",status:"candidate"}]);
  expect(h.result.current.diffOrigin).toBe("preview");
  expect(h.result.current.reviewEpoch).toBe(epochB);
  expect(h.result.current.notice).toBe("Новый предпросмотр готов");
  expect(h.result.current.tab).toBe(tab);
  act(() => h.result.current.setLanguage("en"));
  expect(h.result.current.notice).toBe("Newer preview ready");
  act(() => h.result.current.requestApply(["older.ts","newer.ts"]));
  expect(h.result.current.approval).toBeNull();
  expect(h.calls.map(r => r.op)).toEqual(["sync.preview","sync.preview"]);
});

it.each(["valid", "malformed", "rejected"])("keeps a newest fail-closed staging outcome when older preview completion is %s", async completion => {
  const older = deferred<RpcResponse>();
  const h = setup(r => {
    if (r.op === "sync.preview") return older.promise;
    if (r.op === "sync.diff") return reply(r.op, {staging_id:"other-stage",entries:[row]});
  });
  await waitFor(() => expect(h.result.current.folderId).toBe(folder.id));
  act(() => h.result.current.setStagingId(stage));
  let finishA!: Promise<void>;
  act(() => { finishA = h.result.current.preview(); });
  await act(() => h.result.current.readStaging());
  expect(h.result.current.notice).toContain("different staging ID");
  expect(h.result.current.diffOrigin).toBe("staging");
  expect(h.result.current.diffs).toEqual([]);
  const epochB = h.result.current.reviewEpoch, tab = h.result.current.tab;
  await act(async () => {
    if (completion === "rejected") older.reject(new Error("make-believe old bridge failure"));
    else older.resolve(reply("sync.preview", completion === "valid" ? {files:["older.ts"]} : {files:null}));
    await finishA;
  });
  expect(h.result.current.notice).toContain("different staging ID");
  expect(h.result.current.diffOrigin).toBe("staging");
  expect(h.result.current.diffs).toEqual([]);
  expect(h.result.current.reviewEpoch).toBe(epochB);
  expect(h.result.current.tab).toBe(tab);
  act(() => h.result.current.requestApply([path]));
  expect(h.result.current.approval).toBeNull();
  expect(h.calls.map(r => r.op)).toEqual(["sync.preview","sync.diff"]);
});

it("translates pending local confirmations and outcomes without reissuing any write or translating paths", async () => {
  const h = setup(); await h.stage(); const {result, calls} = h;
  act(() => result.current.requestApply([path]));
  expect(result.current.approval).toMatchObject({title:"Apply changes to local files?", detail:`Staging ID: ${stage}\n${path}`});
  act(() => result.current.setLanguage("ru"));
  expect(result.current.approval).toMatchObject({title:"Применить к локальным файлам?", detail:`Идентификатор staging: ${stage}\n${path}`});
  expect(calls.map(r => r.op)).toEqual(["sync.diff"]);
  await act(async () => result.current.resolveApproval(true));
  expect(result.current.notice).toBe("Локальные изменения применены.");
  act(() => result.current.setLanguage("en"));
  expect(result.current.notice).toBe("Local changes applied.");
  act(() => result.current.requestRollback());
  expect(result.current.approval).toMatchObject({title:"Restore local files?",detail:`Staging ID: ${stage}\nRollback ID: ${id}`});
  act(() => result.current.setLanguage("ru"));
  expect(result.current.approval).toMatchObject({title:"Восстановить локальные файлы?",detail:`Идентификатор staging: ${stage}\nТочка отката: ${id}`});
  await act(async () => result.current.resolveApproval(true));
  expect(result.current.notice).toBe("Локальные файлы восстановлены.");
  expect(result.current.rollbackId).toBeNull();
  expect(calls.map(r => r.op)).toEqual(["sync.diff", "sync.diff", "sync.apply", "sync.diff", "sync.rollback", "sync.diff"]);
});

it("keeps a partial apply receipt and diagnostics on nonzero exit, including after an incomplete rollback", async () => {
  const diagnostic = `postimage changed: ${path}`, errMsg = "CLI: сохраните исходные данные";
  const cliError = bridgeError("partial", "exit_1", "CLI refused the operation", 1);
  let rollbacks = 0;
  const h = setup(r => {
    if (r.op === "sync.apply") return reply(r.op, {status:"partial", applied:[], rollback_id:id, errors:[diagnostic, errMsg]}, {ok:false, exitCode:1, error:cliError});
    if (r.op === "sync.rollback" && ++rollbacks === 1) return reply(r.op, {status:"partial", applied:[], errors:[]}, {ok:false, exitCode:1, error:cliError});
  });
  await h.stage(); await h.apply();
  expect(h.result.current.diffs).toEqual([]); expect(h.result.current.rollbackId).toBe(id);
  expect(h.result.current.notice?.split("\n")).toEqual(expect.arrayContaining(["Local changes were only partially applied.", diagnostic, errMsg, cliError.message, `Rollback ID: ${id}`]));
  act(() => h.result.current.setLanguage("ru"));
  expect(h.result.current.notice?.split("\n")).toEqual(expect.arrayContaining(["Локальные изменения применены лишь частично.", diagnostic, errMsg, `Точка отката: ${id}`]));
  await h.rollback();
  expect(h.result.current.notice).toContain("Локальные файлы восстановлены лишь частично.");
  expect(h.result.current.notice).toContain(id); expect(h.result.current.rollbackId).toBe(id);
  expect(h.calls.map(r => r.op)).toEqual(["sync.diff", "sync.diff", "sync.apply", "sync.rollback"]);
  // No automatic retries. A new confirmation is required for recovery.
  await h.rollback(); expect(h.result.current.rollbackId).toBeNull();
  expect(h.calls.filter(r => r.op === "sync.rollback").map(r => r.params)).toEqual(Array(2).fill({stagingId:stage,rollbackId:id}));
});

it.each([
  {status:"partial", errors:["incomplete"]}, {status:"error", errors:["diagnostic"]},
  {status:"complete", errors:["integrity check failed"]}, {status:"complete", applied:[], skipped:[path]},
  {status:"complete", applied:undefined}, {status:"complete", applied:[path + ".other"]},
  {status:"complete", conflict_copies:[path + ".conflict"]},
])("does not announce full apply on a zero exit with inconsistent evidence: %j", async frame => {
  const h = setup(r => r.op === "sync.apply" ? reply(r.op, {...fullApply, ...frame}) : undefined);
  await h.stage(); await h.apply();
  expect(h.result.current.notice).not.toContain("Local changes applied.");
  expect(h.result.current.notice).toContain(id); expect(h.result.current.rollbackId).toBe(id);
  if ("errors" in frame) expect(h.result.current.notice).toContain(frame.errors![0]);
  if ("skipped" in frame) expect(h.result.current.notice).toContain(path);
  expect(h.result.current.diffs).toEqual([]);
});

it("does not discard a receipt for a rollback error, unfamiliar success status, or mismatched staging", async () => {
  const outcomes = [reply("sync.rollback", {status:"rolled_back", errors:["unrestored entry"]}),
    reply("sync.rollback", {status:"complete"}), reply("sync.rollback", {...fullRollback,staging_id:"wrong-stage"}),
    {ok:false, error:bridgeError("forbidden", "grant_missing", "native grant was not issued")} as RpcResponse];
  const h = setup(r => r.op === "sync.rollback" ? outcomes.shift() : undefined);
  await h.stage(); await h.apply();
  for (const diagnostic of ["unrestored entry", "CLI status: complete", "different staging ID", "native grant was not issued"]) {
    await h.rollback(); expect(h.result.current.rollbackId).toBe(id);
    expect(h.result.current.notice).toContain(diagnostic); expect(h.result.current.notice).toContain(id);
    expect(h.result.current.notice).not.toContain("Local files restored.");
  }
});

it("requires a separate review after an integrity change and never sends a write", async () => {
  let reads = 0;
  const h = setup(r => r.op === "sync.diff" ? reply(r.op, {entries:[{...row, remote_mode: ++reads === 1 ? 0o755 : 0o644}]}) : undefined);
  await h.stage(); await h.apply();
  expect(h.result.current.notice).toContain("The diff changed after review.");
  act(() => h.result.current.setLanguage("ru")); expect(h.result.current.notice).toContain("Diff изменился после просмотра.");
  expect(h.calls.map(r => r.op)).toEqual(["sync.diff", "sync.diff"]);
});

it("retains a delayed partial receipt only for the matching staging and never adopts a mismatched frame", async () => {
  let finish!: (response:RpcResponse) => void;
  let applies = 0;
  const h = setup(r => r.op !== "sync.apply" ? undefined : ++applies === 1 ? new Promise(resolve => { finish=resolve; })
    : reply(r.op, {status:"partial", staging_id:"wrong-stage", rollback_id:"wrong-receipt"}, {ok:false,exitCode:1}));
  await h.stage(); await h.apply();
  act(() => h.result.current.setStagingId("stage-b")); await act(() => h.result.current.readStaging());
  await act(async () => finish(reply("sync.apply", {status:"partial",rollback_id:id}, {ok:false,exitCode:1})));
  expect(h.result.current.rollbackId).toBeNull(); expect(h.result.current.notice).toBeNull();
  await h.stage(); expect(h.result.current.rollbackId).toBe(id);
  await h.apply();
  expect(h.result.current.notice).toContain("different staging ID"); expect(h.result.current.rollbackId).toBe(id);
});

it.each(["missing staging", "multiple results"])("rejects an ambiguous apply receipt: %s", async reason => {
  const frame = {type:"sync.apply", staging_id:stage, ...fullApply};
  const frames = reason === "missing staging" ? [{...frame, staging_id:undefined}] : [frame, {...frame,rollback_id:"other"}];
  const h = setup(r => r.op === "sync.apply" ? reply(r.op, {}, {frames}) : undefined);
  await h.stage(); await h.apply();
  expect(h.result.current.notice).toMatch(/does not identify its staging ID|more than one result/);
  expect(h.result.current.rollbackId).toBeNull(); expect(h.calls.map(r => r.op)).toEqual(["sync.diff", "sync.diff", "sync.apply"]);
});

it("distinguishes the write result from a failed diff refresh and preserves recovery information", async () => {
  let reads = 0;
  const h = setup(r => r.op === "sync.diff" && ++reads >= 3 ? reply(r.op, {}, {frames:[], ok:false, exitCode:3, error: bridgeError("conflict", "exit_3", "E_STALE: inode differs", 3)}) : undefined);
  await h.stage(); await h.apply();
  expect(h.result.current.notice).toContain("Local changes applied.\nCould not refresh the staging diff.");
  expect(h.result.current.notice).toContain("E_STALE: inode differs"); expect(h.result.current.notice).toContain(id);
  expect(h.result.current.diffs).toEqual([]); expect(h.result.current.rollbackId).toBe(id);
  await h.rollback();
  expect(h.result.current.notice).toContain("Local files restored.\nCould not refresh the staging diff.");
  expect(h.result.current.rollbackId).toBeNull();
});

it("localizes malformed patch parser output and keeps the last valid read-only patch", async () => {
  const h = setup(); await waitFor(() => expect(h.result.current.folderId).toBe(folder.id));
  const filename = "Проверка-English.patch";
  act(() => h.result.current.importPatch(patch,filename)); expect(h.result.current.notice).toBe(`Opened ${filename} · read-only`);
  act(() => h.result.current.setLanguage("ru")); expect(h.result.current.notice).toBe(`Открыт ${filename} · только чтение`);
  act(() => h.result.current.importPatch("--- a/notes\n+++ b/notes\n@@ -1,2 +1,2 @@\n-old\n+new\n",filename));
  expect(h.result.current.notice).toMatch(/^Некорректный патч\./);
  act(() => h.result.current.setLanguage("en")); expect(h.result.current.notice).toMatch(/^Invalid patch\./);
  act(() => h.result.current.importPatch("not a diff",filename)); expect(h.result.current.notice).toBe("The file contains no unified diff changes.");
  act(() => h.result.current.importPatch("x".repeat(2*1024*1024+1),filename)); expect(h.result.current.notice).toBe("The file exceeds 2 MiB.");
  expect(h.result.current.diffs[0]?.path).toBe(path);
  act(() => h.result.current.requestApply([path])); expect(h.result.current.approval).toBeNull(); expect(h.calls).toHaveLength(0);
});

it("localizes native preconditions and malformed read results without inventing a file list", async () => {
  let reads = 0;
  const h = setup(r => r.op === "sync.preview" ? reply(r.op, {files:null}) : r.op === "sync.diff" ? ++reads === 1
    ? reply(r.op,{entries:null}) : reply(r.op,{}, {frames:[]}) : undefined);
  await waitFor(() => expect(h.result.current.folderId).toBe(folder.id));
  await act(() => h.result.current.readStaging()); expect(h.result.current.notice).toMatch(/^Enter a staging ID:/); expect(h.calls).toHaveLength(0);
  await act(() => h.result.current.preview()); expect(h.result.current.notice).toMatch(/^The preview result/);
  await h.stage(); expect(h.result.current.notice).toMatch(/^The diff result/);
  await act(() => h.result.current.readStaging()); expect(h.result.current.notice).toBe("sync.diff: missing result frame.");
  act(() => h.result.current.setLanguage("ru")); expect(h.result.current.notice).toBe("sync.diff: отсутствует кадр результата.");
  expect(h.result.current.diffs).toEqual([]);
  const unbound = setup(undefined, false); await waitFor(() => expect(unbound.result.current.info).not.toBeNull());
  act(() => unbound.result.current.setLanguage("en")); await act(() => unbound.result.current.preview());
  expect(unbound.result.current.notice).toBe("Select a local folder first."); expect(unbound.calls).toHaveLength(0);
});
