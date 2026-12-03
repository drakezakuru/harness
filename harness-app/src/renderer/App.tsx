import type { DesktopApiLike } from "./api";
import { LanguageProvider } from "./i18n";
import { QualityShiftProvider } from "./quality/useQualityShift";
import StudioShell from "./shell/StudioShell";
import { StudioProvider } from "./studio";

export default function App({ desktop = globalThis.window?.harnessDesktop }: { desktop?: DesktopApiLike }) {
  return <LanguageProvider><QualityShiftProvider><StudioProvider desktop={desktop}><StudioShell /></StudioProvider></QualityShiftProvider></LanguageProvider>;
}
