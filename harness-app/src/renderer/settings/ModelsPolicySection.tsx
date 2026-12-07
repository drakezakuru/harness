import { useEffect, useId, useRef, useState } from "react";
import { ClipboardCheck, FilePenLine, ListTree, ShieldCheck } from "lucide-react";
import { localModelLabel, useI18n } from "../i18n";
import { permissionLabel, PERMISSION_MODES, type PermissionMode } from "../../shared/permissions";
import { useStudio } from "../studio";
import { useOptionalCycle } from "../cycle/store";
import ModelConnectionForm from "./ModelConnectionForm";

type Resources = NonNullable<ReturnType<typeof useStudio>["resources"]>;
const fields = [
  { key: "tasksMax", label: ["Task limit", "Число задач"], min: 32, max: 1024 },
  { key: "memoryMaxMib", label: ["Memory (MiB)", "Память (МиБ)"], min: 512, max: 6144 },
  { key: "cpuQuotaPercent", label: ["CPU quota (%)", "Квота CPU (%)"], min: 25, max: 400 },
] as const;

function ResourceForm({ saved, onReview }: { saved: Resources; onReview: (value: Resources) => void }) {
  const [value, setValue] = useState({ tasksMax: String(saved.tasksMax), memoryMaxMib: String(saved.memoryMaxMib), cpuQuotaPercent: String(saved.cpuQuotaPercent) });
  const { t } = useI18n();
  const uid = useId();
  const good = (field: typeof fields[number]) => {
    const n = Number(value[field.key]);
    return value[field.key].trim() !== "" && Number.isInteger(n) && n >= field.min && n <= field.max;
  };
  const canReview = fields.every(good) && fields.some(field => Number(value[field.key]) !== saved[field.key]);
  return <form onSubmit={event => {
    event.preventDefault();
    if (canReview) onReview({ tasksMax: Number(value.tasksMax), memoryMaxMib: Number(value.memoryMaxMib), cpuQuotaPercent: Number(value.cpuQuotaPercent) });
  }}>
    <div className="ss-card">
      {fields.map(field => <div className="ss-resource-row" key={field.key}>
        <div>
          <label className="ss-field-name" htmlFor={`${uid}-${field.key}`}>{t(field.label[0], field.label[1])}</label>
          <p className="ss-detail" id={`${uid}-${field.key}-hint`}>{t(`Whole number from ${field.min} to ${field.max}`, `Целое число от ${field.min} до ${field.max}`)}</p>
        </div>
        <input id={`${uid}-${field.key}`} className="ss-input ss-numeric" type="number" required step="1"
          value={value[field.key]} min={field.min} max={field.max} aria-invalid={!good(field)} aria-describedby={`${uid}-${field.key}-hint`}
          onChange={event => setValue({ ...value, [field.key]: event.currentTarget.value })} />
      </div>)}
    </div>
    <div className="ss-actions"><button type="submit" className="ss-button ss-primary" disabled={!canReview}>
      <ClipboardCheck size={15} aria-hidden="true" />{t("Review changes", "Проверить изменения")}
    </button></div>
  </form>;
}

export function ResourcesSection() {
  const { resources, loadResources, requestResources } = useStudio();
  const { t } = useI18n();
  const [attempt, setAttempt] = useState(0);
  const [waiting, setWaiting] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const loader = useRef(loadResources);
  useEffect(() => { loader.current = loadResources; }, [loadResources]);
  useEffect(() => {
    if (resources !== null) return;
    let live = true;
    setWaiting(true);
    setLoadError(null);
    void loader.current().catch((err: unknown) => {
      if (live) setLoadError(err instanceof Error ? err.message : String(err));
    }).finally(() => { if (live) setWaiting(false); });
    return () => { live = false; };
  }, [resources, attempt]);
  return <>
    <div className="ss-note"><FilePenLine aria-hidden="true" size={18} /><div>
      <h4>{t("Local draft", "Локальный черновик")}</h4><p>{t("Confirmed values apply only in this studio. They do not limit your device or change server settings.", "Подтверждённые значения действуют только в этой студии. Они не ограничивают устройство и не меняют настройки сервера.")}</p>
    </div></div>
    <h4 className="ss-subtitle">{t("Profile settings", "Параметры профиля")}</h4>
    {resources !== null
      ? <ResourceForm key={`${resources.tasksMax}/${resources.memoryMaxMib}/${resources.cpuQuotaPercent}`} saved={resources} onReview={requestResources} />
      : <div className="ss-empty"><p role={loadError ? "alert" : "status"}>{waiting ? t("Reading the local profile…", "Читаем локальный профиль…") : loadError ? `${t("Could not read the local profile.", "Не удалось прочитать локальный профиль.")} (${loadError})` : t("Could not read the local profile.", "Не удалось прочитать локальный профиль.")}</p>
          {!waiting && <button type="button" className="ss-button" onClick={() => setAttempt(n => n + 1)}>{t("Try again", "Повторить чтение")}</button>}
        </div>}
  </>;
}

export default function ModelsPolicySection({ section }: { section: "models" | "plan" | "approvals" }) {
  const { client, info, models, model, setModel, permissionMode, setPermissionMode } = useStudio();
  const cycle = useOptionalCycle();
  const { language, t } = useI18n();
  const id = useId();
  const modeId = useId();
  if (section === "plan") {
    const planRequired = cycle?.activeCycle?.planBeforeEdit ?? cycle?.draft?.planBeforeEdit ?? false;
    return <div className="ss-note"><ListTree size={19} aria-hidden="true" /><div>
      <h4>{planRequired ? t("Plan before edit enabled", "План перед правкой включён") : t("Direct edit mode", "Прямой режим правок")}</h4>
      <p>{planRequired
        ? t("The active cycle policy requires an approved plan before editing workspace files (planBeforeEdit = true).", "Политика активного цикла требует утверждения плана перед изменением файлов (planBeforeEdit = true).")
        : t("Edits run without a separate pre-edit plan gate unless enabled in the cycle launch card (planBeforeEdit = false).", "Изменения выполняются без отдельного этапа утверждения плана, если он не включён в карточке запуска (planBeforeEdit = false).")}</p>
    </div></div>;
  }
  if (section === "approvals") return <div className="ss-note"><ShieldCheck size={19} aria-hidden="true" /><div>
    <h4>{t("Confirmation in the conversation", "Подтверждение в диалоге")}</h4><p>{t("When you review changes in Desktop Resources, a card shows the proposed values. Your saved profile stays the same until you confirm.", "После проверки изменений в разделе «Ресурсы приложения» появится карточка с предложенными значениями. Пока вы их не подтвердите, сохранённый профиль не изменится.")}</p>
  </div></div>;
  return <>
    {client ? <ModelConnectionForm client={client} supportsPaste={info?.operations.includes("model.stageKey") === true} /> : <><h4 className="ss-subtitle">{t("Model selection", "Выбор модели")}</h4>
    <div className="ss-card ss-row">
      <div><label className="ss-field-name" htmlFor={id}>{t("Model", "Модель")}</label>
        <p className="ss-detail">{t("This selection is local to the studio. It does not call a provider.", "Локальный выбор для студии, без вызова провайдера.")}</p></div>
      {models.length > 0 ? <select id={id} value={models.includes(model) ? model : ""} className="ss-input" onChange={event => setModel(event.currentTarget.value)}>
        {!models.includes(model) && <option value="" disabled>{t("Not selected", "Не выбрана")}</option>}
        {models.map(name => <option key={name} value={name}>{localModelLabel(name, t)}</option>)}
      </select> : <span className="ss-tag">{t("No models", "Нет моделей")}</span>}
    </div>
    </>}
    <h4 className="ss-subtitle">{t("Permissions", "Разрешения")}</h4>
    <div className="ss-card ss-row">
      <div><label className="ss-field-name" htmlFor={modeId}>{t("Permission mode", "Режим разрешений")}</label></div>
      <select id={modeId} className="ss-input" disabled={Boolean(cycle?.midCycleLocked)} value={permissionMode} onChange={event => setPermissionMode(event.currentTarget.value as PermissionMode)}>
        {PERMISSION_MODES.map(m => <option key={m} value={m}>{permissionLabel(m, language)}</option>)}
      </select>
    </div>
  </>;
}
