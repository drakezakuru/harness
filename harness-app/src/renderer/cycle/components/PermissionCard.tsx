import { useState } from "react";
import DecisionCard from "../../shell/DecisionCard";
import DecisionDiff from "../../shell/DecisionDiff";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import type { PermissionDecision } from "../types";

type Choice = PermissionDecision | "instead";

/**
 * Permission request as a decision card in the composer area (W046-09, mock-up `approve`):
 * «Разрешение» tag, numbered scopes instead of Yes/No, «Запретить / Разрешить», Esc = deny.
 * Persistent scopes stay hidden for high-risk actions. Decisions go through the existing
 * `cycle.permission` IPC; «Сказать, что сделать иначе…» is a denial with a note, never an approval.
 */
export default function PermissionCard() {
  const { activeCycle, resolvePermission } = useCycle();
  const { t } = useI18n();
  const [busy, setBusy] = useState(false);

  if (!activeCycle || !activeCycle.pendingPermission) return null;
  const req = activeCycle.pendingPermission;
  const isHighRisk = req.risk === "high";
  const title = describeRequest(req.action, req.files, req.reason, t);
  const changes = activeCycle.fileChanges?.filter((f) => req.files.includes(f.path)) ?? [];
  const added = changes.reduce((sum, f) => sum + f.added, 0), removed = changes.reduce((sum, f) => sum + f.removed, 0);
  const stat = changes.length ? `+${added} −${removed}` : "";
  // The patch is shown only when the engine supplied one (the fake core does; `cycle.diff` of the real
  // engine carries paths and statuses without line text — see the cycle «Diff» tab).
  const withPatch = changes.filter((f) => f.unified_diff);

  async function decide(decision: PermissionDecision, note?: string) {
    if (busy || !activeCycle) return;
    setBusy(true);
    try {
      await resolvePermission(activeCycle.cycle, req.permission_id, decision, note);
    } finally { setBusy(false); }
  }

  const options: { id: Choice; label: string; description?: string }[] = [
    { id: "allow_once", label: t("Allow", "Разрешить"), description: t("Only this time", "Только один раз") },
    // Persistent scopes stay hidden for high-risk actions (the engine refuses them).
    ...(isHighRisk ? [] : [
      { id: "allow_session" as Choice, label: t("Allow edits in this folder until the session ends", "Разрешить правки в этой папке до конца сессии") },
      { id: "allow_project" as Choice, label: t("Allow in this project (7 days)", "Разрешить в этом проекте (7 дн.)") },
    ]),
    { id: "deny", label: t("Deny", "Запретить"), description: t("The model will see the refusal and propose another way", "Модель получит отказ и предложит другой путь") },
  ];

  return <DecisionCard<Choice>
    label={t("Permission request", "Запрос разрешения")}
    tag={t("Permission", "Разрешение")}
    tone="ok"
    title={title}
    stat={stat}
    preview={withPatch.length ? <DecisionDiff changes={withPatch} /> : undefined}
    options={options}
    initial="allow_once"
    onPick={(id) => decide(id as PermissionDecision)}
    free={{ placeholder: t("Tell the model what to do instead…", "Сказать, что сделать иначе…"), submit: (text) => decide("deny", text) }}
    hint={<><span className="sq-kbd">Esc</span> {t("deny", "запретить")}{isHighRisk && <> · {t("Persistent scopes stay hidden for high-risk actions", "Постоянные разрешения скрыты для рискованных действий")}</>}</>}
    secondary={{ label: t("Deny", "Запретить"), run: () => void decide("deny") }}
    primary={{ label: t("Allow", "Разрешить") }}
    busy={busy}
  />;
}

/** «Write harness/src/a.py» style title: the action in plain words and the first files it touches. */
function describeRequest(action: string, files: string[], reason: string, t: (en: string, ru: string) => string): string {
  const verb = /write|edit|patch|create|delete|remove/i.test(action)
    ? t("Edit", "Правка") : /run|exec|command|shell|bash/i.test(action) ? t("Run", "Запуск") : t("Allow", "Разрешить");
  const target = files.length ? files[0]! + (files.length > 1 ? ` +${files.length - 1}` : "") : action;
  const trimmed = reason.trim();
  if (trimmed && !/^[a-z_]+$/i.test(trimmed)) {
    const base = files[0]?.split(/[\\/]/).pop();
    return base && !trimmed.includes(base) ? `${verb} ${target} (${trimmed})` : trimmed;
  }
  return `${verb} ${target}`;
}
