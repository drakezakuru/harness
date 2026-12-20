import { useState } from "react";
import { useI18n } from "../i18n";
import { SettingsInventoryStatus, useSettingsItems, type NativeSettingsScope } from "./nativeSettings";

export const LIFECYCLE_HOOK_EVENTS = [
  "PreToolUse",
  "PostToolUse",
  "PostToolUseFailure",
  "UserPromptSubmit",
  "Stop",
  "SubagentStart",
  "SubagentStop",
  "PreCompact",
  "PostCompact",
  "Notification",
  "SessionStart",
  "SessionEnd",
] as const;

export interface HookEntry {
  id: string;
  event: (typeof LIFECYCLE_HOOK_EVENTS)[number];
  matcher: string;
  sha256: string;
  trusted: boolean;
  onError: "block" | "warn";
}

const INITIAL_HOOKS: HookEntry[] = [
  {
    id: "hk-1",
    event: "PreToolUse",
    matcher: "write|patch",
    sha256: "9f86d081884c7d659a2feaa0",
    trusted: false,
    onError: "block",
  },
];

export default function HooksSection({ scope }: { scope?: NativeSettingsScope }) {
  const { t } = useI18n();
  const [demoHooks, setHooks] = useState<HookEntry[]>(INITIAL_HOOKS);
  const inventory = useSettingsItems(scope, "hooks", demoHooks);
  const hooks = inventory.items;

  function toggleTrust(id: string) {
    setHooks((prev) => prev.map((h) => (h.id === id ? { ...h, trusted: !h.trusted } : h)));
  }

  return (
    <div className="sx-stack">
      <p className="sx-detail">
        {t(
          "12 lifecycle hook events with sha256 trust confirmation, fail-closed timeout/error blocking, and cleaned env.",
          "12 событий хуков с подтверждением доверия по sha256, fail-closed блокировкой ошибок и очищенным env.",
        )}
      </p>
      <div className="sx-card sx-stack">
        {scope && <SettingsInventoryStatus {...inventory} empty={!hooks.length} />}
        {hooks.map((h) => (
          <div key={h.id} className="sx-s-row">
            <div>
              <strong>{h.event}</strong> ({h.matcher})
              <p className="sx-detail">
                onError: {h.onError} · sha256: {h.sha256}
              </p>
            </div>
            {scope ? <span className="sx-tag">{h.trusted ? t("Trusted hook", "Хук доверен") : t("Not trusted", "Нет доверия")}</span> : <button type="button" className="sx-button" onClick={() => toggleTrust(h.id)}>
              {h.trusted ? t("Trusted hook", "Хук доверен") : t("Trust sha256", "Доверять sha256")}
            </button>}
          </div>
        ))}
      </div>
    </div>
  );
}
