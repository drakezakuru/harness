import { useState } from "react";
import { useI18n } from "../i18n";
import { SettingsInventoryStatus, useSettingsItems, type NativeSettingsScope } from "./nativeSettings";

export interface SkillIndexItem {
  name: string;
  description: string;
  sha256: string;
  trusted: boolean;
}

const DEFAULT_SKILLS: SkillIndexItem[] = [
  {
    name: "bugfix-triage",
    description: "Read-only reproduction checklist & targeted regression verification",
    sha256: "e3b0c44298fc1c149afbf4c8996fb924",
    trusted: true,
  },
];

export default function SkillsSection({ scope }: { scope?: NativeSettingsScope }) {
  const { t } = useI18n();
  const [demoSkills, setSkills] = useState<SkillIndexItem[]>(DEFAULT_SKILLS);
  const inventory = useSettingsItems(scope, "skills", demoSkills);
  const skills = inventory.items;
  const [selected, setSelected] = useState<string | null>(null);

  function toggleTrust(name: string) {
    setSkills((prev) => prev.map((s) => (s.name === name ? { ...s, trusted: !s.trusted } : s)));
  }

  const active = skills.find((s) => s.name === selected);

  return (
    <div className="ss-stack">
      <p className="ss-detail">
        {t(
          "Progressive SKILL.md disclosure: index is loaded upfront; body opens via read-only skill_view inside <untrusted_content>. Remote skills.search is disabled offline.",
          "Прогрессивное раскрытие SKILL.md: в контекст попадает только индекс; тело читается через skill_view в <untrusted_content>. Удалённый поиск отключён офлайн.",
        )}
      </p>
      <div className="ss-card ss-stack">
        {scope && <SettingsInventoryStatus {...inventory} empty={!skills.length} />}
        {skills.map((sk) => (
          <div key={sk.name} className="ss-row">
            <div>
              <strong>{sk.name}</strong>
              <p className="ss-detail">{sk.description}</p>
              <small>sha256: {sk.sha256.slice(0, 12)}…</small>
            </div>
            <div className="ss-row">
              <button type="button" className="ss-button" onClick={() => setSelected(sk.name)}>
                {t("Inspect", "Просмотреть")}
              </button>
              {scope ? <span className="ss-tag">{sk.trusted ? t("Trusted", "Доверен") : t("Not trusted", "Нет доверия")}</span> : <button type="button" className="ss-button" onClick={() => toggleTrust(sk.name)}>
                {sk.trusted ? t("Trusted", "Доверен") : t("Trust sha256", "Доверять sha256")}
              </button>}
            </div>
          </div>
        ))}
      </div>
      {active && (
        <div className="ss-card" role="region" aria-label={t("Skill preview", "Просмотр скилла")}>
          <strong>{active.name}</strong>
          <p>{active.description}</p>
        </div>
      )}
    </div>
  );
}
