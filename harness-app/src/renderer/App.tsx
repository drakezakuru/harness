import { useState } from "react";
import type { DesktopApiLike } from "./api";
import { LanguageProvider } from "./i18n";
import { QualityShiftProvider } from "./quality/useQualityShift";
import StudioShell from "./shell/StudioShell";
import { StudioProvider, useStudio } from "./studio";
import { useOptionalCycle } from "./cycle/store";
import { PresetCards, PresetsSidebarGroup, SavePresetDialog, type PresetApplyHandler } from "./presets";

function StudioComposition() {
  const studio = useStudio();
  const cycle = useOptionalCycle();
  const [saveSource, setSaveSource] = useState<{ sessionId: string | null; turn?: number } | null>(null);
  const current = cycle?.activeCycle && !["stopped", "completed", "error", "crashed"].includes(cycle.activeCycle.state)
    ? cycle.activeCycle : null;
  const onApply: PresetApplyHandler = (_preset, result) => {
    const session = result.session;
    // Truthful, because the Desktop bridge cannot open the created core session yet (no `session.open` in
    // contract 4): the core made the session, this window does not switch to it.
    if (session) studio.announce({ en: `Preset applied. Session ${session} is created in the project folder; this window does not switch to it yet.`,
      ru: `Пресет применён. Сессия ${session} создана в папке проекта; это окно пока не переключается на неё.` });
    // The browser preview has no core: nothing was created, the cards only demonstrate the flow.
    else studio.announce({ en: "Preset selected. The web preview does not create sessions.", ru: "Пресет выбран. В веб-предпросмотре сессии не создаются." });
  };
  return <>
    <StudioShell
      presetCards={<PresetCards onApply={onApply} />}
      presetsGroup={<PresetsSidebarGroup onApply={onApply} />}
      onSavePreset={() => setSaveSource({ sessionId: current?.session ?? null })}
    />
    <SavePresetDialog open={saveSource !== null} sessionId={saveSource?.sessionId}
      onClose={() => setSaveSource(null)} />
  </>;
}

export default function App({ desktop = globalThis.window?.harnessDesktop }: { desktop?: DesktopApiLike }) {
  return <LanguageProvider><QualityShiftProvider><StudioProvider desktop={desktop}><StudioComposition /></StudioProvider></QualityShiftProvider></LanguageProvider>;
}
