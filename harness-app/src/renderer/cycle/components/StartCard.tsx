import { UUID_RE } from "../../../shared/contract";
import { permissionLabel, PERMISSION_MODES, type PermissionMode } from "../../../shared/permissions";
import { useI18n } from "../../i18n";
import { CYCLE_PRESETS } from "../presets";
import { useCycle } from "../store";
import type { CyclePresetId } from "../types";

export default function StartCard({
  folderId,
  folderName,
  currentPermission = "ask",
  recommendedRoles = ["lead", "critic-general", "security-auditor", "qa-engineer", "reviewer"],
  onStarted,
}: {
  folderId: string | null;
  folderName: string;
  currentPermission?: PermissionMode;
  recommendedRoles?: readonly string[];
  onStarted?: () => void;
}) {
  const { draft, draftOpen, selectPreset, updateDraft, cancelStartCard, confirmStart, engineMode, busy, resuming, resumeFolderMismatch, midCycleLocked, statusLoading, statusUnavailable } = useCycle();
  const { language, t } = useI18n();

  if (!draftOpen || !draft) return null;

  const real = engineMode === "real";
  const hasBoundFolder = Boolean(folderId && UUID_RE.test(folderId));
  const tokensValid = draft.maxTokens === undefined || (Number.isSafeInteger(draft.maxTokens) && draft.maxTokens > 0);
  const canStart = draft.goal.trim().length >= 1 && draft.goal.length <= 20_000 && tokensValid && !busy && (!real || (hasBoundFolder && !midCycleLocked && !resumeFolderMismatch && !statusLoading && !statusUnavailable));

  return (
    <section
      className="cy-card cy-start-card"
      role="region"
      aria-label={t("Cycle launch configuration", "Настройка запуска цикла")}
    >
      <header className="cy-card-head">
        <h3>{resuming ? t("Resume cycle", "Возобновить цикл") : t("Start cycle", "Запуск цикла")}</h3>
        <small>{folderName} · {real ? t("Real mode", "Реальный режим") : t("Simulation", "Симуляция")}</small>
      </header>

      <div className="cy-field">
        <label htmlFor="cy-preset">{t("Preset", "Пресет")}</label>
        <select
          id="cy-preset"
          value={draft.preset}
          onChange={(e) => selectPreset(e.currentTarget.value as CyclePresetId, currentPermission)}
        >
          {CYCLE_PRESETS.map((p) => (
            <option key={p.id} value={p.id}>
              {language === "ru" ? p.labelRu : p.labelEn}
            </option>
          ))}
        </select>
        {draft.overrideBadge && (
          <span className="badge" data-testid="preset-override-badge">
            {t("Mode capped / overridden", "Режим ограничен / изменён")}
          </span>
        )}
      </div>

      <div className="cy-field">
        <label htmlFor="cy-goal">{t("Goal", "Цель")}</label>
        <textarea
          id="cy-goal"
          rows={3}
          value={draft.goal}
          onChange={(e) => updateDraft({ goal: e.currentTarget.value })}
          placeholder={t("Describe the goal for this cycle (1..20,000 chars)", "Опишите цель цикла (1..20 000 символов)")}
        />
      </div>

      <div className="cy-row">
        <label>
          <span>{t("Permission mode", "Режим разрешений")}</span>
          <select
            aria-label={t("Cycle permission mode", "Режим разрешений цикла")}
            value={draft.permission}
            onChange={(e) =>
              updateDraft({
                permission: e.currentTarget.value as PermissionMode,
                overrideBadge: true,
              })
            }
          >
            {PERMISSION_MODES.map((m) => (
              <option key={m} value={m}>
                {permissionLabel(m, language)}
              </option>
            ))}
          </select>
        </label>

        <label>
          <span>{t("Role", "Роль")}</span>
          <select
            aria-label={t("Cycle role", "Роль цикла")}
            value={draft.role}
            onChange={(e) => updateDraft({ role: e.currentTarget.value })}
          >
            {recommendedRoles.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        </label>
      </div>

      <div className="cy-row">
        <label>
          <input
            type="checkbox"
            checked={draft.planBeforeEdit}
            onChange={(e) => updateDraft({ planBeforeEdit: e.currentTarget.checked })}
          />{" "}
          {t("Plan before edit (read-only first)", "План перед правками (сначала read-only)")}
        </label>

        <label>
          <span>{t("Deadline", "Срок")}</span>
          <select
            aria-label={t("Deadline mode", "Режим срока")}
            value={draft.deadlineKind}
            onChange={(e) => updateDraft({ deadlineKind: e.currentTarget.value as "minutes" | "until_stop" })}
          >
            <option value="minutes">{t("Minutes", "По таймеру")}</option>
            <option value="until_stop">{t("Until stop", "До стопа")}</option>
          </select>
        </label>
      </div>

      {draft.deadlineKind === "minutes" && (
        <label>
          <span>{t("Minutes (1..1440)", "Минут (1..1440)")}</span>
          <input
            type="number"
            min={1}
            max={1440}
            value={draft.deadlineMinutes}
            onChange={(e) => updateDraft({ deadlineMinutes: Math.max(1, Math.min(1440, Number(e.currentTarget.value) || 30)) })}
          />
        </label>
      )}

      <div className="cy-row">
        <label>{t("Network policy", "Правила сети")}
          <select value={draft.network} onChange={e => updateDraft({ network: e.currentTarget.value === "gate" ? "gate" : "denied" })}>
            <option value="denied">{t("Denied", "Запрещена")}</option>
            <option value="gate">{t("Require approval", "По разрешению")}</option>
          </select>
        </label>
        <label>{t("Token limit (optional)", "Лимит токенов (необязательно)")}
          <input type="number" min={1} step={1} value={draft.maxTokens ?? ""} onChange={e => updateDraft({ maxTokens: e.currentTarget.value ? Number(e.currentTarget.value) : undefined })} />
        </label>
      </div>
      {real && !hasBoundFolder && <p role="status">{t("Choose a workspace folder before starting a real cycle.", "Выберите рабочую папку перед запуском реального цикла.")}</p>}
      {real && statusLoading && <p role="status">{t("Checking cycle status…", "Проверка статуса циклов…")}</p>}
      {real && statusUnavailable && <p role="status">{t("The local agent engine is unavailable. Retry cycle status; if the problem persists, reinstall Sqwidix from the official package.", "Локальный движок агента недоступен. Повторите проверку статуса. Если это не поможет, переустановите Sqwidix из официального пакета.")}</p>}
      {resumeFolderMismatch && <p role="status">{t("Switch back to the cycle’s workspace to resume it.", "Вернитесь в рабочую папку цикла, чтобы возобновить его.")}</p>}
      {real && midCycleLocked && !busy && <p role="status">{t("A cycle is already running in this workspace.", "В этой рабочей папке уже идёт цикл.")}</p>}
      <div className="cy-actions">
        <button type="button" onClick={cancelStartCard} disabled={busy}>
          {t("Cancel", "Отмена")}
        </button>
        <button
          type="button"
          disabled={!canStart}
          onClick={() => {
            void confirmStart({ folderId, folderName }).then((snap) => {
              if (snap) onStarted?.();
            });
          }}
        >
          {busy ? t("Starting…", "Запуск…") : resuming ? t("Resume from checkpoint", "Возобновить с контрольной точки") : t("Start", "Старт")}
        </button>
      </div>
    </section>
  );
}
