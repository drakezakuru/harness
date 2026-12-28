import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { AppInfo, FolderDto, PermissionMode } from "../shared/ipc";
import { parsePermissionMode } from "../shared/permissions";
import { CycleProvider } from "./cycle/store";
import { DesktopClient, newId, type DesktopApiLike } from "./api/client";
import { copy, CopyError, errorCopy, textFor, useI18n, type Copy } from "./i18n";
import { useConversations } from "./studio/conversations";
import type { PersistenceIssue } from "./studio/conversationPersistence";
import { useStudioDiffDrafts } from "./components/studioDiffDrafts";
import { useBackendsRegistry } from "./studio/backends";
import { usePreferences, validResources } from "./studio/preferences";
import { useBeforeLeave } from "./studio/useBeforeLeave";
import { ParticipantNotesProvider } from "./studio/participantNotes";
import { useReview, type Ask } from "./studio/review";
import type { Approval, ResourceDraft, TabId } from "./studio/types";
export type * from "./studio/types";

type PendingApproval = Omit<Approval, "title" | "detail"> & { title: Copy; detail: Copy };
const exampleFolderName = copy("Example project", "Пример проекта");
const restoreWarning = copy(
  "Local conversation was not restored. Existing local data was left unchanged; make an explicit edit to save a new valid record.",
  "Локальный диалог не восстановлен. Существующие локальные данные не изменены; для сохранения новой корректной записи нужно явное изменение.",
);
const persistenceWarnings: Record<PersistenceIssue, Copy> = {
  "invalid-schema-v1": restoreWarning,
  "storage-read-failed": restoreWarning,
  "write-failed": copy(
    "Local draft not saved. The latest draft stays pending in this window; a later edit or page lifecycle flush can retry saving.",
    "Черновик не сохранён. Последняя версия остаётся в этом окне; сохранение можно повторить следующим изменением или при смене жизненного цикла страницы.",
  ),
};
function useStudioState(client: DesktopClient | null) {
  const {language, t} = useI18n();
  const [info,setInfo] = useState<AppInfo|null>(null), [folders,setFolders] = useState<FolderDto[]>([]);
  const [folderId,setFolderId] = useState<string|null>(null), [notice,setNotice] = useState<Copy|null>(null);
  const [persistenceIssue,setPersistenceIssue] = useState<PersistenceIssue|null>(null);
  const currentFolder = useRef(folderId);
  // A slow initial folder.list must not undo choices made while the dialog was open.
  const unbound = useRef(new Set<string>());
  currentFolder.current = folderId;
  const [sidebar,setSidebar] = useState(true);
  const [settings,setSettings] = useState<string|null>(null), [palette,setPalette] = useState(false);
  const [tabs,setTabs] = useState<TabId[]>([]), [tab,setTab] = useState<TabId|null>(null), [closedTabs,setClosedTabs] = useState<TabId[]>([]);
  const [approval,setApproval] = useState<PendingApproval|null>(null);
  const pending = useRef<{id: string; work: () => void | Promise<void>} | null>(null);
  const dismiss = useCallback(() => { pending.current = null; setApproval(null); },[]);
  const ask: Ask = (source,title,detail,work,inspect) => {
    if (pending.current) { setNotice(copy("Finish the current request first.", "Сначала ответьте на открытый запрос.")); return; }
    setSettings(null); setPalette(false);
    if (window.innerWidth < 900) setTab(null);
    const id = newId();
    pending.current = {id, work}; setApproval({id,title,detail,inspect,localOnly:true,source});
  };
  function resolveApproval(allow:boolean) {
    const request = pending.current;
    if (!request || approval?.id !== request.id) return;
    dismiss();
    if (allow) void Promise.resolve().then(request.work).catch(e => setNotice(errorCopy(e)));
  }
  function openTab(id:TabId) {
    setTabs(ts=>ts.includes(id)?ts:[...ts,id]);
    setClosedTabs(ts=>ts.filter(item=>item!==id));
    setTab(id); setPalette(false);
  }
  function closeTab(id:TabId) {
    const next=tabs.filter(v=>v!==id);
    setTabs(next);
    setClosedTabs(ts=>[id,...ts.filter(item=>item!==id)].slice(0,12));
    if (id===tab) setTab(next.at(-1)??null);
  }
  function reopenTab(id:TabId) {
    if (!closedTabs.includes(id)) return;
    openTab(id);
  }
  const review = useReview(client,folderId,()=>openTab("diff"),ask,dismiss,setNotice);
  function switchFolder(id:string|null) {
    if (currentFolder.current === id) return;
    review.reset(); currentFolder.current = id; setFolderId(id);
  }
  const reportPersistenceIssue = useCallback((issue: PersistenceIssue | null) => setPersistenceIssue(issue), []);
  const {stopThread,exampleThread,openFolderHome,...chat} = useConversations(
    folderId,
    id => switchFolder(folders.some(f => f.id === id) ? id : null),
    dismiss,
    reportPersistenceIssue,
  );
  const diffDrafts = useStudioDiffDrafts(chat.thread?.id ?? null,folderId,review.diffOrigin,review.stagingId,review.reviewEpoch,review.diffs);
  const hasLineDrafts = [...diffDrafts.files.values()].some(file => [...file.texts.values()].some(text => text.trim().length > 0));
  useBeforeLeave(chat.hasComposerDrafts || hasLineDrafts);
  const backends = useBackendsRegistry();
  const permissionMode = backends.activeScope.settings.approvalMode;
  const setPermissionMode = useCallback((mode: PermissionMode) => {
    backends.updateScopedSettings({ approvalMode: parsePermissionMode(mode) });
  }, [backends.updateScopedSettings]);
  const canDefaultFolder = useRef(true);
  canDefaultFolder.current = folderId === null && !chat.thread && !chat.draft && review.diffOrigin === "none" && !review.stagingId;
  const chooser = useRef<Promise<void | {error: Copy}> | null>(null);
  const {saveResources,...prefs} = usePreferences();
  const activeResources = backends.activeBackendId === "local" ? prefs.resources : backends.activeScope.settings.resources;
  const activeModel = backends.activeScope.llm.model || chat.model;
  const setModel = useCallback((name: string) => {
    chat.setModel(name);
    backends.updateScopedLlm({ model: name });
  }, [chat.setModel, backends.updateScopedLlm]);
  const loadResources = useCallback(async () => {},[]); // The local draft is loaded with appearance preferences.
  useEffect(() => {
    if (!client) return;
    let live=true;
    void client.appInfo().then(v=>{ if(live) setInfo(v); }).catch(e=>{ if(live) setNotice(errorCopy(e)); });
    void client.listFolders().then(snapshot => {
      if (!live) return;
      const initial = snapshot.filter(folder => !unbound.current.has(folder.id));
      setFolders(current => [...current, ...initial.filter(folder => !current.some(item => item.id === folder.id))]);
      if (canDefaultFolder.current) setFolderId(prev => prev ?? initial[0]?.id ?? null);
    }).catch(e => { if (live) setNotice(errorCopy(e)); });
    return () => { live=false; };
  },[client]);
  function chooseFolder(onError?: (error: Copy) => void) {
    const report = async (attempt: Promise<void | {error: Copy}>) => {
      const outcome = await attempt;
      if (outcome) (onError ?? setNotice)(outcome.error);
    };
    if (chooser.current) return report(chooser.current);
    const choose = async () => {
      try {
        const f = client ? await client.chooseFolder() : {id:"local-example",name:exampleFolderName.en};
        if (!f) return;
        unbound.current.delete(f.id);
        setFolders(all=>all.some(v=>v.id===f.id)?all:[...all,f]);
        if (f.id !== currentFolder.current) { openFolderHome(f.id); switchFolder(f.id); }
        if (!client) setNotice(copy("Example project added. No files on this device were opened.", "Добавлена демонстрационная папка. Файлы устройства не открывались."));
      } catch(e) { return {error: errorCopy(e)}; }
    };
    chooser.current = choose().finally(() => { chooser.current = null; });
    return report(chooser.current);
  }
  const folderLabel = (f: FolderDto): Copy => !client && f.id === "local-example" ? exampleFolderName : f.name;
  const visibleFolders = folders.map(f => ({...f, name:textFor(folderLabel(f),language)}));
  function forgetFolder(id:string) {
    const folder = folders.find(f=>f.id===id); if (!folder) return;
    const name = folderLabel(folder);
    ask(client?"workspace":"studio",copy("Unlink folder?", "Отвязать папку?"),copy(`${textFor(name,"en")}\nFiles on disk will not be deleted.`, `${textFor(name,"ru")}\nФайлы на диске не удаляются.`),async () => {
      if (client && !await client.forgetFolder(id)) throw new CopyError("Could not unlink the folder.", "Не удалось отвязать папку.");
      unbound.current.add(id);
      setFolders(all=>all.filter(f=>f.id!==id)); if(id===currentFolder.current) { openFolderHome(null); switchFolder(null); }
    });
  }
  function requestResources(v:ResourceDraft) {
    if (!validResources(v)) { setNotice(copy("A resource value is outside the allowed range.", "Один из лимитов вне допустимого диапазона.")); return; }
    const values={...v};
    const targetBackendId = backends.activeBackendId;
    ask("studio",copy("Save the local profile?", "Сохранить локальный профиль?"),copy(
      `Tasks: ${v.tasksMax} · Memory: ${v.memoryMaxMib} MiB · CPU: ${v.cpuQuotaPercent}%. Nothing will be sent to a server.`,
      `Задачи: ${v.tasksMax} · Память: ${v.memoryMaxMib} МиБ · CPU: ${v.cpuQuotaPercent}%. На сервер ничего не отправляется.`),
      () => {
        if (targetBackendId === "local") {
          const saved = saveResources(values);
          backends.updateScopedSettings({ resources: values }, "local");
          setNotice(saved
            ? copy("Local profile saved.", "Локальный профиль сохранён.")
            : copy("Could not save the local profile. The changes were applied in this window.", "Не удалось сохранить локальный профиль. Изменения применены в этом окне."));
        } else {
          backends.updateScopedSettings({ resources: values }, targetBackendId);
          setNotice(copy("Local profile saved.", "Локальный профиль сохранён."));
        }
      });
  }
  function requestStopThread(id:string) {
    const item=chat.threads.find(v=>v.id===id);
    if(item?.running) ask("studio",copy("Stop the local example?", "Остановить локальный пример?"),item.title,()=>stopThread(id));
  }
  const visibleApproval: Approval|null = approval && {...approval,title:textFor(approval.title,language),detail:textFor(approval.detail,language)};
  const persistenceNotice = persistenceIssue === null ? null : persistenceWarnings[persistenceIssue];
  const visibleNotices = [notice, persistenceNotice].filter((value): value is Copy => value !== null);
  const visibleNotice = visibleNotices.length ? visibleNotices.map(value => textFor(value, language)).join("\n") : null;
  function submit(...args: Parameters<typeof chat.submit>) {
    const target = chat.submit(...args);
    if (target && !chat.thread) diffDrafts.attachToNewThread(target);
    return target;
  }
  const announce = useCallback((value: Copy) => setNotice(value), []);
  return { ...chat,model:activeModel,setModel,submit,...prefs,resources:activeResources,...review, diffDrafts,tabs,tab,closedTabs,openTab,closeTab,reopenTab,hidePane:()=>setTab(null),togglePane:()=>tab?setTab(null):openTab(tabs.at(-1)??"diff"),
    client,native:!!client,info,folders:visibleFolders,folderId,folderName:visibleFolders.find(f=>f.id===folderId)?.name??t("Local studio","Локальная студия"),chooseFolder,forgetFolder,
    selectFolder:(id:string)=>{ if(id!==currentFolder.current && folders.some(f=>f.id===id)){ openFolderHome(id); switchFolder(id); } },sidebar,toggleSidebar:()=>setSidebar(s=>!s),
    settings,openSettings:(section="general")=>{setPalette(false);setSettings(section);},closeSettings:()=>setSettings(null),palette,setPalette,
    approval:visibleApproval,resolveApproval,permissionMode,setPermissionMode,notice:visibleNotice,clearNotice:()=>{setNotice(null);setPersistenceIssue(null);},loadResources,requestResources,requestStopThread,
    backends,
    announce,
    openExample:()=>{exampleThread();review.openExample();} };
}
const StudioContext = createContext<ReturnType<typeof useStudioState>|null>(null);
export function StudioProvider({desktop,children}:{desktop?:DesktopApiLike;children:ReactNode}) {
  const client = useMemo(() => desktop ? new DesktopClient(desktop) : null, [desktop]);
  const state = useStudioState(client);
  const backendScope = useMemo(() => ({
    backendId: state.backends.activeBackendId,
    engineMode: state.backends.activeScope.settings.cycleEngineMode,
    hasExplicitMode: state.backends.hasExplicitLocalCycleMode,
    setEngineMode: (mode: "fake" | "real") => state.backends.updateScopedSettings({ cycleEngineMode: mode }, state.backends.activeBackendId),
  }), [state.backends.activeBackendId, state.backends.activeScope.settings.cycleEngineMode, state.backends.hasExplicitLocalCycleMode, state.backends.updateScopedSettings]);
  return <StudioContext.Provider value={state}><CycleProvider client={client} folderId={state.folderId} backendScope={backendScope}><ParticipantNotesProvider>{children}</ParticipantNotesProvider></CycleProvider></StudioContext.Provider>;
}
export function useStudio() {
  const s=useContext(StudioContext); if(!s) throw new Error("StudioProvider missing"); return s;
}
export function useOptionalStudio() {
  return useContext(StudioContext);
}
