import React from "react";
import { createRoot } from "react-dom/client";
import { EVENT_CHANNEL, type BridgeEvent, type HarnessDesktopApi, type RpcRequest, type RpcResponse } from "../shared/ipc";
import App from "./App";
import "./style.css";

interface GlobalTauri {
  core: { invoke<T>(cmd: string, args?: Record<string, unknown>): Promise<T> };
  event: {
    listen<T>(event: string, handler: (e: { payload: T }) => void): Promise<() => void>;
  };
}

function installTauriBridge(): void {
  const win = globalThis.window as (Window & { __TAURI__?: GlobalTauri }) | undefined;
  if (!win || win.harnessDesktop || !win.__TAURI__) return;
  const tauri = win.__TAURI__;
  const api: HarnessDesktopApi = {
    rpc: (request: RpcRequest) => tauri.core.invoke<RpcResponse>("harness_rpc", { request }),
    onEvent: (listener: (event: BridgeEvent) => void) => {
      let unlisten: (() => void) | null = null;
      let cancelled = false;
      void tauri.event.listen<BridgeEvent>(EVENT_CHANNEL, (ev) => listener(ev.payload)).then((fn) => {
        if (cancelled) fn();
        else unlisten = fn;
      });
      return () => {
        cancelled = true;
        if (unlisten) unlisten();
      };
    },
  };
  win.harnessDesktop = api;
}

installTauriBridge();

const root = document.getElementById("root");
if (!root) throw new Error("root element missing");
createRoot(root).render(<React.StrictMode><App /></React.StrictMode>);
