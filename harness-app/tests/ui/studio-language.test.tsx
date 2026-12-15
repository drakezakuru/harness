// @vitest-environment jsdom
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { LanguageProvider, systemLanguage, useI18n } from "../../src/renderer/i18n";
import { StudioProvider, useStudio } from "../../src/renderer/studio";

afterEach(() => { cleanup(); vi.restoreAllMocks(); localStorage.clear(); });
const wrapper = ({children}:{children:ReactNode}) => <LanguageProvider><StudioProvider>{children}</StudioProvider></LanguageProvider>;
const mount = () => renderHook(() => ({...useStudio(), ...useI18n()}), {wrapper});

it("follows a Russian browser locale until an explicit choice is saved, then keeps that choice", () => {
  vi.spyOn(navigator, "language", "get").mockReturnValue("ru-RU");
  const ru=mount();
  expect(ru.result.current.language).toBe("ru");
  expect(document.documentElement.lang).toBe("ru");
  ru.unmount(); vi.restoreAllMocks();
  const view=mount();
  expect(view.result.current.language).toBe("en");
  expect(document.documentElement.lang).toBe("en");
  expect(document.title).toBe("Sqwidix — Workspace");
  expect(view.result.current.folderName).toBe("Local studio");
  act(()=>view.result.current.setLanguage("ru"));
  expect(document.documentElement.lang).toBe("ru");
  expect(document.title).toBe("Sqwidix — Рабочая область");
  view.unmount(); const reopened=mount();
  expect(reopened.result.current.language).toBe("ru");
  expect(reopened.result.current.folderName).toBe("Локальная студия");
  act(()=>reopened.result.current.setLanguage("en"));
  expect(document.documentElement.lang).toBe("en");
});

it("translates an open sample and pending decision but never rewrites user messages, drafts, tab IDs or file paths", () => {
  const {result}=mount();
  act(()=>result.current.openExample());
  act(()=>result.current.submit("Не переводить: src/данные.ts"));
  act(()=>result.current.setDraft("Мой draft.txt"));
  act(()=>result.current.requestResources({tasksMax:99,memoryMaxMib:1024,cpuQuotaPercent:75}));
  const threadId=result.current.thread!.id;
  const userId=result.current.thread!.messages.at(-2)!.id;
  const title=result.current.thread!.title;
  expect(result.current.approval?.title).toBe("Save the local profile?");
  expect(title).not.toMatch(/[а-яё]/i);
  act(()=>result.current.setLanguage("ru"));
  expect(result.current.approval?.title).toBe("Сохранить локальный профиль?");
  expect(result.current.thread?.id).toBe(threadId);
  expect(result.current.thread?.title).not.toBe(title);
  expect(result.current.thread?.messages.find(m=>m.id===userId)?.text).toBe("Не переводить: src/данные.ts");
  expect(result.current.draft).toBe("Мой draft.txt");
  expect(result.current.diffs[0]?.path).toBe("docs/welcome.md");
  expect(result.current.tab).toBe("diff");
  act(()=>result.current.resolveApproval(false));
  expect(result.current.resources.tasksMax).not.toBe(99);
});

it("preserves a separate composer draft when an inline review note is sent", () => {
  const {result}=mount();
  act(()=>result.current.openExample());
  act(()=>result.current.setDraft("not ready to send"));
  act(()=>result.current.submit("src/main.ts:3 — Keep this line"));
  expect(result.current.draft).toBe("not ready to send");
  act(()=>result.current.submit(result.current.draft, "composer"));
  expect(result.current.draft).toBe("");
});

it("moves an unsent draft into a thread started from a line comment", () => {
  const {result}=mount();
  act(()=>result.current.setDraft("separate next message"));
  act(()=>result.current.submit("src/view.ts:2 — comment"));
  expect(result.current.thread?.title).toBe("src/view.ts:2 — comment");
  expect(result.current.draft).toBe("separate next message");
});

it("never selects an unlinked folder when going back to its former thread", async () => {
  const {result}=mount();
  await act(()=>result.current.chooseFolder());
  const folderId=result.current.folderId!;
  act(()=>result.current.submit("作業 — user thread", "composer"));
  const id=result.current.thread!.id;
  act(()=>result.current.forgetFolder(folderId));
  await act(async()=>result.current.resolveApproval(true));
  act(()=>result.current.selectThread(id));
  expect(result.current.folderId).toBeNull();
  expect(result.current.folderName).toBe("Local studio");
  expect(result.current.thread!.title).toBe("作業 — user thread");
});

it("does not clear a newer UI-selected folder or draft when the initial folder list arrives late", async () => {
  let finish!: (response:{ok:true;data:unknown})=>void;
  const desktop={async rpc(request: import("../../src/shared/ipc").RpcRequest): Promise<import("../../src/shared/ipc").RpcResponse> {
    if(request.type === "folder.list") return new Promise(res=>{finish=res;});
    if(request.type === "folder.choose") return {ok:true,data:{id:"b",name:"B"}};
    return {ok:true,data:{version:"1",profile:"missing",operations:[],platform:"linux",cli:"harness"}};
  },onEvent(){return ()=>{};}};
  const {result}=renderHook(useStudio,{wrapper:({children}:{children:ReactNode})=><LanguageProvider><StudioProvider desktop={desktop}>{children}</StudioProvider></LanguageProvider>});
  await act(()=>result.current.chooseFolder()); act(()=>result.current.setDraft("keep"));
  await act(async()=>finish({ok:true,data:[{id:"a",name:"A"}]}));
  expect(result.current.folders.map(f=>f.id).sort()).toEqual(["a","b"]);
  expect(result.current.folderId).toBe("b"); expect(result.current.folderName).toBe("B"); expect(result.current.draft).toBe("keep");
});

it("ignores invalid saved language values without replacing other appearance preferences", () => {
  localStorage.setItem("harness.studio.language.v1", "de");
  localStorage.setItem("harness.studio.preferences.v1", JSON.stringify({theme:"zai-light",fontSize:17,codeFontSize:12}));
  const {result}=mount(); expect(result.current.language).toBe("en");
  act(()=>result.current.setLanguage("ru"));
  expect(result.current.theme).toBe("zai-light");
  expect(result.current.fontSize).toBe(17); expect(result.current.codeFontSize).toBe(12);
});

it("still switches languages if browser storage is blocked", () => {
  vi.spyOn(Storage.prototype,"getItem").mockImplementation(()=>{throw new Error("blocked")});
  vi.spyOn(Storage.prototype,"setItem").mockImplementation(()=>{throw new Error("blocked")});
  const {result}=mount(); expect(result.current.language).toBe("en");
  act(()=>result.current.setLanguage("ru")); expect(result.current.t("Review","Просмотр")).toBe("Просмотр");
});

it("maps system locales: ru* → Russian, everything else → English", () => {
  for (const ru of ["ru", "ru-RU", "ru_UA", "RU-ru"]) expect(systemLanguage(ru)).toBe("ru");
  for (const en of ["en-US", "uk-UA", "be-BY", "de", "", null, "rus"]) expect(systemLanguage(en)).toBe("en");
});
