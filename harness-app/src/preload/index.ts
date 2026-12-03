// Preload: the ONLY API the sandboxed renderer sees. No exec, no fs, no child_process, no argv construction —
// just a typed RPC channel whose payload is parsed and allowlisted in the main process.
import { contextBridge, ipcRenderer } from "electron";
import { EVENT_CHANNEL, RPC_CHANNEL, type BridgeEvent, type HarnessDesktopApi, type RpcResponse } from "../shared/ipc";

const api: HarnessDesktopApi = {
  rpc: (request) => ipcRenderer.invoke(RPC_CHANNEL, request) as Promise<RpcResponse>,
  onEvent: (listener) => {
    const wrapped = (_event: unknown, payload: BridgeEvent) => listener(payload);
    ipcRenderer.on(EVENT_CHANNEL, wrapped);
    return () => ipcRenderer.removeListener(EVENT_CHANNEL, wrapped);
  },
};

if (process.sandboxed !== true) throw new Error("Sqwidix renderer sandbox is required");
Object.defineProperty(globalThis, "__sqwidixSandboxed", { value: true });
contextBridge.exposeInMainWorld("harnessDesktop", api);
