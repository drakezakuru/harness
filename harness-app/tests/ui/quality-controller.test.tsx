// @vitest-environment jsdom
import {act, cleanup, renderHook} from "@testing-library/react";
import {afterEach, beforeEach, expect, it, vi} from "vitest";
import {QualityShiftProvider, useQualityShift} from "../../src/renderer/quality/useQualityShift";

const start = Date.UTC(2026,10,30,12), minute=60_000;
const key="harness.studio.quality-session.v1";
const mount=()=>renderHook(useQualityShift,{wrapper:QualityShiftProvider});
beforeEach(()=>{localStorage.clear();sessionStorage.clear();vi.useFakeTimers();vi.setSystemTime(start);});
afterEach(()=>{cleanup();vi.useRealTimers();vi.restoreAllMocks();});
it("proposes but does not run or persist a chat command before confirmation",()=>{
  const {result}=mount(); let handled=false;
  act(()=>{handled=result.current.requestCommand("работай 3 часа: Проверить интерфейс");});
  expect(handled).toBe(true);expect(result.current.proposal).toEqual({minutes:180,objective:"Проверить интерфейс"});
  expect(result.current.shift).toBeNull();expect(sessionStorage.getItem(key)).toBeNull();
  act(()=>result.current.cancelProposal());expect(result.current.proposal).toBeNull();
  act(()=>{handled=result.current.requestCommand("please discuss how to work for 3 hours")});expect(handled).toBe(false);
});
it("reveals without replacing a typed offer, starting a fresh shift, or touching an active checkpoint",()=>{
  const {result}=mount();
  act(()=>result.current.revealReview()); expect(result.current.proposal).toEqual({minutes:180,objective:""});
  act(()=>result.current.requestCommand("work 11 min: Review labels")); const typed=result.current.proposal;
  expect(typed).toEqual({minutes:11,objective:"Review labels"});
  act(()=>result.current.revealReview()); expect(result.current.proposal).toBe(typed);
  expect(sessionStorage.getItem(key)).toBeNull();
  act(()=>result.current.launch("Inspect fields",37)); const started=sessionStorage.getItem(key);
  act(()=>result.current.revealReview()); expect(result.current.open).toBe(true);
  expect(result.current.proposal).toBeNull();expect(sessionStorage.getItem(key)).toBe(started);
});
it("runs at most one due pass per foreground return, keeps the deadline, and restores a terminal result without fake work",()=>{
  let visible=true;vi.spyOn(document,"visibilityState","get").mockImplementation(()=>visible?"visible":"hidden");
  const v=mount();act(()=>v.result.current.launch("Review labels",180));
  expect(v.result.current.shift?.passes).toBe(1);
  visible=false;act(()=>{document.dispatchEvent(new Event("visibilitychange"));vi.advanceTimersByTime(40*minute);});
  expect(v.result.current.shift?.passes).toBe(1);
  visible=true;act(()=>document.dispatchEvent(new Event("visibilitychange")));
  expect(v.result.current.shift?.passes).toBe(2);expect(v.result.current.shift?.deadline).toBe(start+180*minute);
  v.unmount();vi.setSystemTime(start+181*minute);const w=mount();
  expect(w.result.current.shift?.status).toBe("completed");expect(w.result.current.shift?.passes).toBe(2);
});
it("refuses to replace an active objective and keeps explicit Stop across reload",()=>{
  const v=mount();act(()=>v.result.current.launch("Check layout",180));
  act(()=>{v.result.current.requestCommand("work 1 hour: Other task");v.result.current.launch("Other task",60);});
  expect(v.result.current.proposal).toBeNull();expect(v.result.current.shift?.objective).toBe("Check layout");
  act(()=>v.result.current.stop());const passes=v.result.current.shift!.passes;
  v.unmount();vi.setSystemTime(start+60*minute);const w=mount();expect(w.result.current.shift?.status).toBe("stopped");
  act(()=>vi.advanceTimersByTime(10*minute));expect(w.result.current.shift?.passes).toBe(passes);
  act(()=>w.result.current.clear());expect(sessionStorage.getItem(key)).toBeNull();
});
it("writes completion observed on reload before the clock can move back and resurrect it",()=>{
  const v=mount();act(()=>v.result.current.launch("Review labels",10));v.unmount();
  vi.setSystemTime(start+12*minute);const w=mount();expect(w.result.current.shift?.status).toBe("completed");
  w.unmount();vi.setSystemTime(start+2*minute);const x=mount();expect(x.result.current.shift?.status).toBe("completed");
});
it("does not silently remove the visible checkpoint when removal from storage fails",()=>{
  const v=mount();act(()=>v.result.current.launch("Review labels",10));act(()=>v.result.current.stop());
  vi.spyOn(Storage.prototype,"removeItem").mockImplementation(()=>{throw Error("blocked")});
  act(()=>v.result.current.clear());expect(v.result.current.shift?.status).toBe("stopped");expect(v.result.current.persistenceError).toBe("clear");
});
it("does not adopt a thread title for a command with no explicit goal",()=>{
  const v=mount();act(()=>v.result.current.requestCommand("work 5 min"));expect(v.result.current.proposal?.objective).toBe("");
});
it("keeps unrelated drafts and transcripts out of the session checkpoint even when a check fails",()=>{
  const root=document.createElement("main");root.className="studio-shell";root.innerHTML='<textarea>PRIVATE-DRAFT</textarea><article>PRIVATE-THREAD</article>';document.body.append(root);
  try {const v=mount();act(()=>v.result.current.launch("Verify controls",3));
    const saved=sessionStorage.getItem(key)!;expect(saved).toContain("Verify controls");expect(saved).not.toMatch(/PRIVATE/);
    expect(localStorage.getItem(key)).toBeNull();act(()=>vi.advanceTimersByTime(3*minute));expect(v.result.current.shift?.status).toBe("completed");
  } finally {root.remove();}
});
