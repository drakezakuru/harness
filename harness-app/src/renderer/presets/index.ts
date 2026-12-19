// Session presets UI (W046-04). Slots for the shell (Z4 `StudioShell`):
//   presetCards  → <PresetCards onApply={…} />         on the empty screen («продолжить с этим контекстом»)
//   presetsGroup → <PresetsSidebarGroup onApply={…} /> the «Пресеты» group in the sidebar
//   onSavePreset → () => setSavePreset({ sessionId, turn }) from the task menu «··· → Сохранить как пресет»,
//                  then render <SavePresetDialog open sessionId turn onClose … />
// Nothing here imports from renderer/shell/** or renderer/components/**. The save dialog is a lazy chunk (W046-18).
import { createElement, lazy, Suspense } from "react";
import type { ImportPresetDialogProps } from "./ImportPresetDialog";
import type { SavePresetDialogProps } from "./SavePresetDialog";
import "./presets.css";

export { PresetCards, PresetsSidebarGroup, type PresetApplyHandler, type PresetCardsProps, type PresetsSidebarGroupProps } from "./PresetList";
export {
  describePreset, presetAge, PresetFolderRequired, presetSlug, resetDemoPresets, usePresets,
  type PresetApplyResult, type PresetArchiveChoice, type PresetImportResult, type PresetSaveRequest, type PresetSummary,
} from "./store";
export type { ImportPresetDialogProps, SavePresetDialogProps };

const LazySavePresetDialog = lazy(() => import("./SavePresetDialog"));
const LazyImportPresetDialog = lazy(() => import("./ImportPresetDialog"));

/** What the shell hands over when the user picks «Сохранить как пресет» for a task. */
export type PresetSource = { sessionId: string | null; turn?: number };

/** Renders nothing until opened; the dialog code loads on first open. */
export function SavePresetDialog(props: SavePresetDialogProps) {
  if (!props.open) return null;
  return createElement(Suspense, { fallback: null }, createElement(LazySavePresetDialog, props));
}

/** Lazy import dialog (IPC 5 `presets.import`, W049-10). */
export function ImportPresetDialog(props: ImportPresetDialogProps) {
  if (!props.open) return null;
  return createElement(Suspense, { fallback: null }, createElement(LazyImportPresetDialog, props));
}
