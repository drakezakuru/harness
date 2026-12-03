// @vitest-environment jsdom
import {act, cleanup, fireEvent, render, renderHook, screen} from "@testing-library/react";
import type {ReactNode} from "react";
import {afterEach,expect,it} from "vitest";
import {StudioProvider,useStudio} from "../../src/renderer/studio";
import { PermissionCard } from "../../src/renderer/components/PermissionCard";

const mount = () => renderHook(useStudio,{wrapper:({children}:{children:ReactNode})=><StudioProvider>{children}</StudioProvider>});
const wouldWarn = () => {
  const attempt = new Event("beforeunload",{cancelable:true});
  window.dispatchEvent(attempt); return attempt.defaultPrevented;
};
afterEach(()=>{cleanup();localStorage.clear();});

it("warns before leaving with a nonempty composer draft, including drafts in another thread, and keeps persisted state strictly local",()=>{
  const {result,unmount}=mount();
  expect(wouldWarn()).toBe(false);
  act(()=>result.current.openExample()); expect(wouldWarn()).toBe(false);
  act(()=>result.current.setDraft("Private unsent draft")); expect(wouldWarn()).toBe(true);
  act(()=>result.current.newThread()); expect(wouldWarn()).toBe(true);
  act(()=>result.current.goBack()); act(()=>result.current.submit(result.current.draft,"composer"));
  expect(wouldWarn()).toBe(false);
  act(()=>result.current.setDraft("Private unsent draft"));
  expect(wouldWarn()).toBe(true);
  expect(localStorage.getItem("sqwidix:conversations_v1")).toContain("Private unsent draft");
  unmount(); expect(wouldWarn()).toBe(false);
});

it("protects typed alternative instructions but does not interfere with a blank or dismissed approval",()=>{
  const approval={id:"local-choice",source:"studio" as const,localOnly:true as const,title:"Save a local preference?",detail:"No files will be changed."};
  const view=render(<PermissionCard approval={approval} decide={()=>{}} steer={()=>{}}/>);
  expect(wouldWarn()).toBe(false);
  const input=screen.getByRole("textbox",{name:"Tell the model what to do instead"});
  fireEvent.change(input,{target:{value:"Review one more change first"}}); expect(wouldWarn()).toBe(true);
  view.unmount(); expect(wouldWarn()).toBe(false);
});

it("warns for a hidden unsent line comment and releases the guard on discard or review replacement",()=>{
  const {result}=mount();
  act(()=>result.current.openExample()); const entry=result.current.diffs[0]!;
  const at={sourceIndex:4,side:"new" as const,number:2};
  act(()=>result.current.diffDrafts.open(entry,at)); expect(wouldWarn()).toBe(false);
  act(()=>result.current.diffDrafts.edit(entry,at,"check wording")); expect(wouldWarn()).toBe(true);
  act(()=>result.current.hidePane()); expect(wouldWarn()).toBe(true);
  act(()=>result.current.diffDrafts.discard(entry,at)); expect(wouldWarn()).toBe(false);
  act(()=>result.current.diffDrafts.edit(entry,at,"only in this patch"));
  act(()=>result.current.importPatch("--- a/other\n+++ b/other\n@@ -1 +1 @@\n-one\n+two\n","other.diff"));
  expect(wouldWarn()).toBe(false);
});
