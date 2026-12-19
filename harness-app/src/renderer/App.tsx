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
  const onApply: PresetApplyHandler = (preset, result) => {
    const session = result.session;
    // W047-12: switch the window to a thread linked to the created core session.
    if (session) {
      studio.openSessionThread(
        session,
        preset.name,
        `Session ${session} created from preset «${preset.name}».`,
      );
      studio.announce({
        en: `Preset applied. Switched to session ${session}.`,
        ru: `Пресет применён. Переключено на сессию ${session}.`,
      });
    }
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
