// Session presets UI (W046-04). The shell mounts `PresetCards` (empty screen), `PresetsSidebarGroup` (sidebar)
// and opens `SavePresetDialog` from the task menu «··· → Сохранить как пресет». The dialog is a lazy chunk (W046-18).
import { createElement, lazy, Suspense } from "react";
import type { SavePresetDialogProps } from "./SavePresetDialog";
import "./presets.css";

export { PresetCards, PresetsSidebarGroup, type PresetApplyHandler } from "./PresetList";
export { describePreset, usePresets, type PresetApplyResult, type PresetSummary } from "./store";
export type { SavePresetDialogProps };

const LazySavePresetDialog = lazy(() => import("./SavePresetDialog"));

/** Renders nothing until opened; the dialog code loads on first open. */
export function SavePresetDialog(props: SavePresetDialogProps) {
  if (!props.open) return null;
  return createElement(Suspense, { fallback: null }, createElement(LazySavePresetDialog, props));
}
