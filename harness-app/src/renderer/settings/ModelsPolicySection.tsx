import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { ClipboardCheck, FilePenLine, ListTree, ShieldCheck } from "lucide-react";
import { localModelLabel, useI18n } from "../i18n";
import { permissionLabel, PERMISSION_MODES, type PermissionMode } from "../../shared/permissions";
import { useStudio } from "../studio";
import { validateBackendUrl, type BackendsRegistry } from "../studio/backends";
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
      : <div className="ss-empty"><p role="status">{waiting ? t("Reading the local profile…", "Читаем локальный профиль…") : t("Could not read the local profile.", "Не удалось прочитать локальный профиль.")}</p>
          {!waiting && loadError && <p role="alert" className="ss-detail">{loadError}</p>}
          {!waiting && <button type="button" className="ss-button" onClick={() => setAttempt(n => n + 1)}>{t("Try again", "Повторить чтение")}</button>}
        </div>}
  </>;
}

function BackendLlmScopeCard({ backends }: { backends: BackendsRegistry }) {
  const { t } = useI18n();
  const uid = useId();
  const { activeBackend, activeScope } = backends;
  const [modelInput, setModelInput] = useState(activeScope.llm.model);
  const [baseUrlInput, setBaseUrlInput] = useState(activeScope.llm.baseUrl);
  const [urlError, setUrlError] = useState<string | null>(null);

  function saveLlmScope(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setUrlError(null);
    const trimmedUrl = baseUrlInput.trim();
    if (trimmedUrl) {
      const check = validateBackendUrl(trimmedUrl);
      if (!check.ok) {
        setUrlError(
          check.errorCode === "embedded_credentials"
            ? t("Do not include credentials in the LLM Base URL.", "Не включайте учётные данные в Base URL LLM.")
            : t("Enter a valid http:// or https:// LLM Base URL.", "Укажите корректный Base URL LLM (http:// или https://)."),
        );
        return;
      }
      backends.updateScopedLlm({
        model: modelInput.trim() || activeScope.llm.model,
        baseUrl: check.url,
      });
      setBaseUrlInput(check.url);
    } else {
      backends.updateScopedLlm({
        model: modelInput.trim() || activeScope.llm.model,
        baseUrl: "",
      });
    }
  }

  return (
    <section aria-label={t("Backend LLM scope", "Настройки LLM бэкенда")}>
      <h4 className="ss-subtitle">
        {t("Backend LLM scope", "Настройки LLM бэкенда")} · {activeBackend.id}
      </h4>
      <form className="ss-card ss-stack ss-backend-llm-form" autoComplete="off" onSubmit={saveLlmScope}>
        <div className="ss-row">
          <label className="ss-field-name" htmlFor={`${uid}-scoped-model`}>
            {t("Scoped model ID", "ID модели бэкенда")}
          </label>
          <input
            id={`${uid}-scoped-model`}
            type="text"
            aria-label={t("Scoped model ID", "ID модели бэкенда")}
            className="ss-input"
            value={modelInput}
            onChange={(event) => setModelInput(event.currentTarget.value)}
          />
        </div>
        <div className="ss-row">
          <label className="ss-field-name" htmlFor={`${uid}-scoped-baseurl`}>
            {t("LLM Base URL override", "Переопределение Base URL LLM")}
          </label>
          <input
            id={`${uid}-scoped-baseurl`}
            type="text"
            aria-label={t("LLM Base URL override", "Переопределение Base URL LLM")}
            className="ss-input"
            placeholder={activeBackend.url}
            value={baseUrlInput}
            onChange={(event) => {
              setBaseUrlInput(event.currentTarget.value);
              setUrlError(null);
            }}
          />
        </div>
        {urlError && (
          <p role="alert" className="ss-detail ss-backend-error ss-row-pad">
            {urlError}
          </p>
        )}
        <div className="ss-row">
          <div>
            <span className="ss-field-name">{t("LLM probe state", "Статус проверки LLM")}</span>
            <p className="ss-detail">{activeScope.llm.probeMessage ?? activeScope.llm.probeState}</p>
          </div>
          <div className="ss-row">
            <select
              aria-label={t("LLM probe state", "Статус проверки LLM")}
              className="ss-input"
              value={activeScope.llm.probeState}
              onChange={(event) =>
                backends.updateScopedLlm({
                  probeState: event.currentTarget.value as "idle" | "reachable" | "unreachable",
                })
              }
            >
              <option value="idle">{t("idle", "не проверялось")}</option>
              <option value="reachable">{t("reachable", "доступен")}</option>
              <option value="unreachable">{t("unreachable", "недоступен")}</option>
            </select>
            <button type="submit" className="ss-button">
              {t("Save LLM scope", "Сохранить настройки LLM")}
            </button>
          </div>
        </div>
      </form>
    </section>
  );
}

export default function ModelsPolicySection({ section }: { section: "models" | "plan" | "approvals" }) {
  const { client, info, models, model, setModel, permissionMode, setPermissionMode, backends } = useStudio();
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
    {backends && <BackendLlmScopeCard key={backends.activeBackendId} backends={backends} />}
  </>;
}
