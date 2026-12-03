import React from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import "./styles/tokens.css";
import "./styles/app.css";

// Host bridge (`window.harnessDesktop = { rpc, onEvent }`) is injected strictly by Electron preload or Tauri init-bridge.
const root = document.getElementById("root");
if (!root) throw new Error("root element missing");
createRoot(root).render(<React.StrictMode><App /></React.StrictMode>);
