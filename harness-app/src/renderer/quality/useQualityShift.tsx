import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { collectChecks } from "./checks";
import { isValidShiftObjective, parseShiftCommand, PASS_INTERVAL_MS, reconcileShift, recordPass, restoreShift, startShift, stopShift, type QualityShift } from "./shift";

const KEY = "harness.studio.quality-session.v1";
export type QualityShiftLifecycleStage = "lazy-factory" | "lazy-fulfilled" | "lazy-rejected" |
  "proposal-commit" | "proposal-cleanup" | "summary-commit" | "summary-cleanup" | "empty-commit" | "empty-cleanup";
export type QualityShiftRenderBranch = "proposal" | "summary" | "empty";
// Only an exact true from the local fixture enables observation. Garbage or absence is a no-op,
// and this flag is never a readiness, authority or controller input.
type LifecycleGlobal = typeof globalThis & {
  __SQWIDIX_QA_LIFECYCLE_DIAGNOSTICS__?: unknown;
  __SQWIDIX_QA_LIFECYCLE_RECORDS__?: unknown;
};
const lifecycleRecords = "__SQWIDIX_QA_LIFECYCLE_RECORDS__";
const lifecycleStages = new Set<QualityShiftLifecycleStage>(["lazy-factory", "lazy-fulfilled", "lazy-rejected", "proposal-commit", "proposal-cleanup", "summary-commit", "summary-cleanup", "empty-commit", "empty-cleanup"]);
type RenderEntryRecord = { kind: "render-entry"; branch: QualityShiftRenderBranch; at: number | null };
export function qualityShiftLifecycleDiagnosticsEnabled() {
  return (globalThis as LifecycleGlobal).__SQWIDIX_QA_LIFECYCLE_DIAGNOSTICS__ === true;
}
export function markQualityShiftLifecycle(stage: QualityShiftLifecycleStage) {
  if (!qualityShiftLifecycleDiagnosticsEnabled()) return;
  const records = (globalThis as LifecycleGlobal)[lifecycleRecords];
  // Only a present fixture-provisioned array is written. Missing/invalid/full input deliberately skips.
  if (!Array.isArray(records) || records.length >= 64 || !lifecycleStages.has(stage)) return;
  const monotonic = performance.now();
  records.push({ stage, at: Number.isFinite(monotonic) ? Math.round(monotonic * 1000) / 1000 : null });
}
export function markQualityShiftRenderEntry(branch: QualityShiftRenderBranch) {
  if (!qualityShiftLifecycleDiagnosticsEnabled()) return;
  const records = (globalThis as LifecycleGlobal)[lifecycleRecords];
  // Invocation is not a commit or readiness signal; it shares only the fixture's bounded channel.
  if (!Array.isArray(records) || records.length >= 64 ||
    (branch !== "proposal" && branch !== "summary" && branch !== "empty")) return;
  const monotonic = performance.now();
  const entry: RenderEntryRecord = { kind: "render-entry", branch, at: Number.isFinite(monotonic) ? Math.round(monotonic * 1000) / 1000 : null };
  records.push(entry);
}
type Proposal = NonNullable<ReturnType<typeof parseShiftCommand>>;
type PersistenceError = "save" | "clear" | null;
interface Controller {
  shift: QualityShift | null; proposal: Proposal | null; now: number; open: boolean; storageAvailable: boolean; persistenceError: PersistenceError;
  requestId: number; proposalRevision: number; revealReview():void; requestCommand(text:string):boolean; propose(minutes:number,objective?:string):void;
  launch(objective:string,minutes:number):void; stop():void; clear():void; cancelProposal():void; checkNow():void; setOpen(open:boolean):void;
}
const idle: Controller = {shift:null,proposal:null,now:0,open:false,storageAvailable:false,persistenceError:null,requestId:0,proposalRevision:0,revealReview:()=>{},requestCommand:()=>false,propose:()=>{},launch:()=>{},stop:()=>{},clear:()=>{},cancelProposal:()=>{},checkNow:()=>{},setOpen:()=>{}};
const Context=createContext<Controller>(idle);
function load() {
  try {
    const value=sessionStorage.getItem(KEY);
    if(!value) return {shift:null,available:true};
    try { return {shift:value.length<=32000 ? restoreShift(JSON.parse(value),Date.now()) : null,available:true}; }
    catch {return {shift:null,available:true};}
  } catch { return {shift:null,available:false}; }
}
export function QualityShiftProvider({children}:{children:ReactNode}) {
  const [initial]=useState(load), [shift,setShift]=useState<QualityShift|null>(initial.shift), current=useRef(shift);
  const [proposal,setProposal]=useState<Proposal|null>(null), [open,setOpen]=useState(false);
  // A reveal is a UI event, not part of the shift or its checkpoint.
  const [requestId,setRequestId]=useState(0), [proposalRevision,setProposalRevision]=useState(0);
  const [now,setNow]=useState(Date.now), [storageAvailable,setStorageAvailable]=useState(initial.available);
  const [persistenceError,setError]=useState<PersistenceError>(null);
  const clock=useRef({at:Math.max(Date.now(),initial.shift?.updatedAt??0),mono:performance.now()});
  const instant=useCallback(()=>{
    const mono=performance.now(); const at=Math.max(Date.now(), clock.current.at + Math.max(0,mono-clock.current.mono));
    clock.current={at,mono}; return Math.floor(at);
  },[]);
  const persist=useCallback((value:QualityShift)=>{
    try {sessionStorage.setItem(KEY,JSON.stringify(value)); setStorageAvailable(true);setError(null);}
    catch {
      // If writes are blocked, remove a stale active copy instead of silently resurrecting a stopped shift.
      if(value.status!=="active") {try {sessionStorage.removeItem(KEY);} catch { /* The panel warns that the previous checkpoint may still exist. */ }}
      setStorageAvailable(false);setError("save");
    }
  },[]);
  const save=useCallback((value:QualityShift)=>{current.current=value;setShift(value);persist(value);},[persist]);
  const checkNow=useCallback(()=>{
    const s=current.current;if(!s||s.status!=="active")return;
    const at=instant();setNow(at);
    const next=reconcileShift(s,at);
    if(next.status!=="active"){save(next);return;}
    if(document.visibilityState==="visible" && (s.lastPassAt===null || at-s.lastPassAt>=PASS_INTERVAL_MS)){
      save(recordPass(s,collectChecks(document),at));return;
    }
    // Checkpoint the clock separately from measurements. Never invent passes for elapsed time.
    if(next.updatedAt!==s.updatedAt)save(next);
  },[instant,save]);
  const active=shift?.status==="active";
  useEffect(()=>{if(initial.shift)persist(initial.shift);},[initial,persist]);
  useEffect(()=>{
    if(!active)return;
    let timer:number|undefined;
    function watch(){
      window.clearInterval(timer);timer=undefined;checkNow();
      if(document.visibilityState==="visible")timer=window.setInterval(checkNow,1000);
    }
    function flush(){const s=current.current;if(s)save(reconcileShift(s,instant()));}
    watch();document.addEventListener("visibilitychange",watch);window.addEventListener("pageshow",watch);window.addEventListener("pagehide",flush);
    return ()=>{window.clearInterval(timer);document.removeEventListener("visibilitychange",watch);window.removeEventListener("pageshow",watch);window.removeEventListener("pagehide",flush);};
  },[active,checkNow,instant,save]);
  const showReview=useCallback((command?:Proposal)=>{
    setRequestId(id=>id+1);
    if(current.current?.status==="active"){setOpen(true);return;}
    setNow(instant());
    // A new text command resets the form even if it parses to the same minutes and goal.
    if(command)setProposalRevision(id=>id+1);
    setProposal(existing=>command??existing??{minutes:180,objective:""});
  },[instant]);
  const revealReview=useCallback(()=>showReview(),[showReview]);
  const propose=useCallback((minutes:number,objective="")=>{
    if(Number.isInteger(minutes)&&minutes>=1&&minutes<=180)showReview({minutes,objective:isValidShiftObjective(objective)?objective:""});
  },[showReview]);
  const requestCommand=useCallback((text:string)=>{
    const parsed=parseShiftCommand(text);if(!parsed)return false;
    propose(parsed.minutes,parsed.objective);return true;
  },[propose]);
  const launch=useCallback((objective:string,minutes:number)=>{
    if(current.current?.status==="active"||!isValidShiftObjective(objective)||!Number.isInteger(minutes)||minutes<1||minutes>180)return;
    const at=instant();setNow(at);save(startShift(objective,minutes,at));setProposal(null);setOpen(false);
  },[instant,save]);
  const stop=useCallback(()=>{const s=current.current;if(s?.status==="active"){const at=instant();setNow(at);save(stopShift(s,at));}},[instant,save]);
  const clear=useCallback(()=>{
    if(current.current?.status==="active")return;
    try {sessionStorage.removeItem(KEY);setStorageAvailable(true);setError(null);}
    catch {setStorageAvailable(false);setError("clear");return;}
    current.current=null;setShift(null);setOpen(false);
  },[]);
  const cancelProposal=useCallback(()=>setProposal(null),[]);
  const controller=useMemo<Controller>(()=>({shift,proposal,open,setOpen,now,storageAvailable,persistenceError,requestId,proposalRevision,revealReview,requestCommand,propose,launch,stop,clear,cancelProposal,checkNow}),[shift,proposal,open,now,storageAvailable,persistenceError,requestId,proposalRevision,revealReview,requestCommand,propose,launch,stop,clear,cancelProposal,checkNow]);
  return <Context.Provider value={controller}>{children}</Context.Provider>;
}
export const useQualityShift=()=>useContext(Context);
