import { useId, useState, type FormEvent } from "react";
import { KeyRound, Plus, Server, Trash2 } from "lucide-react";
import { useI18n } from "../i18n";
import { useOptionalStudio } from "../studio";
import type { AddBackendErrorCode, BackendKind } from "../studio/backends";

export default function BackendSwitcher() {
  const studio = useOptionalStudio();
  const backends = studio?.backends;
  const { t } = useI18n();
  const uid = useId();
  const [adding, setAdding] = useState(false);
  const [idInput, setIdInput] = useState("");
  const [labelInput, setLabelInput] = useState("");
  const [urlInput, setUrlInput] = useState("");
  const [kindInput, setKindInput] = useState<BackendKind>("remote");
  const [formError, setFormError] = useState<string | null>(null);

  if (!backends) return null;

  const { activeBackend, activeKey, profiles } = backends;
  const hasKey = backends.hasBackendKey(activeBackend.id);

  function displayLabel(profile: { id: string; label: string }) {
    if (profile.id === "local" && profile.label === "Local Sqwidix") {
      return t("Local Sqwidix", "Локальный Sqwidix");
    }
    return profile.label;
  }

  function errorText(code: AddBackendErrorCode): string {
    switch (code) {
      case "empty_label":
        return t("Enter a backend label.", "Укажите название бэкенда.");
      case "empty":
        return t("Enter a backend URL.", "Укажите URL бэкенда.");
      case "disallowed_scheme":
        return t("Only http:// and https:// backend URLs are allowed.", "Разрешены только URL со схемой http:// или https://.");
      case "embedded_credentials":
        return t("Do not include credentials in the backend URL; enter keys on screen only.", "Не включайте учётные данные в URL бэкенда; вводите ключ только на экране.");
      case "query_or_hash":
        return t("Backend URL must not contain query parameters or a URL fragment.", "URL бэкенда не должен содержать параметры запроса или фрагмент.");
      case "duplicate_id":
        return t("A backend with this ID already exists.", "Бэкенд с таким ID уже существует.");
      case "invalid_id":
        return t("Enter a valid backend ID (letters, digits, hyphens, underscores).", "Укажите корректный ID бэкенда (буквы, цифры, дефисы, подчёркивания).");
      default:
        return t("Enter a valid http:// or https:// backend URL.", "Укажите корректный URL бэкенда (http:// или https://).");
    }
  }

  function handleAddSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setFormError(null);
    const result = backends!.addBackend({
      id: idInput,
      label: labelInput,
      url: urlInput,
      kind: kindInput,
    });
    if (!result.ok) {
      setFormError(errorText(result.errorCode));
      return;
    }
    setIdInput("");
    setLabelInput("");
    setUrlInput("");
    setKindInput("remote");
    setAdding(false);
  }

  return (
    <section className="sx-backend-bar" aria-label={t("Backend switcher", "Переключатель бэкендов")}>
      <div className="sx-backend-bar-main">
        <div className="sx-backend-select-group">
          <label className="sx-backend-label" htmlFor={`${uid}-backend-select`}>
            <Server size={14} aria-hidden="true" />
            <span>{t("Active backend", "Активный бэкенд")}</span>
          </label>
          <select
            id={`${uid}-backend-select`}
            aria-label={t("Active backend", "Активный бэкенд")}
            className="sx-s-input"
            value={activeBackend.id}
            onChange={(event) => backends.selectBackend(event.currentTarget.value)}
          >
            {profiles.map((profile) => (
              <option key={profile.id} value={profile.id}>
                {displayLabel(profile)} ({profile.url})
              </option>
            ))}
          </select>
          <span className="sx-tag" data-backend-kind={activeBackend.kind}>
            {activeBackend.kind === "local" ? t("local", "локальный") : t("remote", "удалённый")}
          </span>
        </div>

        <div className="sx-backend-key-group">
          <label className="sx-backend-label" htmlFor={`${uid}-backend-key`}>
            <KeyRound size={14} aria-hidden="true" />
            <span>{t("API key", "Ключ API")}</span>
          </label>
          <input
            id={`${uid}-backend-key`}
            type="password"
            aria-label={t("Backend API key", "Ключ API бэкенда")}
            autoComplete="new-password"
            spellCheck={false}
            className="sx-s-input sx-backend-key-input"
            placeholder={t("In-memory only", "Только в памяти")}
            value={activeKey}
            onChange={(event) => backends.setBackendKey(event.currentTarget.value, activeBackend.id)}
          />
          <span className="sx-tag">
            {hasKey ? t("Key in memory", "Ключ в памяти") : t("No key", "Нет ключа")}
          </span>
          <button
            type="button"
            className="sx-button"
            disabled={!hasKey}
            onClick={() => backends.clearBackendKey(activeBackend.id)}
          >
            {t("Clear key", "Очистить ключ")}
          </button>
        </div>

        <div className="sx-backend-actions">
          <button
            type="button"
            className="sx-button"
            aria-expanded={adding}
            onClick={() => {
              setFormError(null);
              setAdding((open) => !open);
            }}
          >
            <Plus size={14} aria-hidden="true" />
            {t("Add backend", "Добавить бэкенд")}
          </button>
          {activeBackend.id !== "local" && (
            <button
              type="button"
              className="sx-button"
              onClick={() => backends.removeBackend(activeBackend.id)}
            >
              <Trash2 size={14} aria-hidden="true" />
              {t("Remove backend", "Удалить бэкенд")}
            </button>
          )}
        </div>
      </div>

      {adding && (
        <form className="sx-backend-form" autoComplete="off" onSubmit={handleAddSubmit}>
          <div className="sx-backend-form-grid">
            <label className="sx-backend-field">
              <span>{t("Backend ID", "ID бэкенда")}</span>
              <input
                type="text"
                aria-label={t("Backend ID", "ID бэкенда")}
                className="sx-s-input"
                placeholder="remote-eu"
                value={idInput}
                onChange={(event) => setIdInput(event.currentTarget.value)}
              />
            </label>
            <label className="sx-backend-field">
              <span>{t("Backend label", "Название бэкенда")}</span>
              <input
                type="text"
                aria-label={t("Backend label", "Название бэкенда")}
                className="sx-s-input"
                placeholder={t("Remote EU", "Удалённый EU")}
                value={labelInput}
                onChange={(event) => setLabelInput(event.currentTarget.value)}
              />
            </label>
            <label className="sx-backend-field">
              <span>{t("Backend URL", "URL бэкенда")}</span>
              <input
                type="text"
                aria-label={t("Backend URL", "URL бэкенда")}
                className="sx-s-input"
                placeholder="https://eu.sqwidix.example"
                value={urlInput}
                onChange={(event) => setUrlInput(event.currentTarget.value)}
              />
            </label>
            <label className="sx-backend-field">
              <span>{t("Backend kind", "Тип бэкенда")}</span>
              <select
                aria-label={t("Backend kind", "Тип бэкенда")}
                className="sx-s-input"
                value={kindInput}
                onChange={(event) => setKindInput(event.currentTarget.value === "local" ? "local" : "remote")}
              >
                <option value="remote">{t("Remote", "Удалённый")}</option>
                <option value="local">{t("Local", "Локальный")}</option>
              </select>
            </label>
          </div>
          {formError && (
            <p role="alert" className="sx-detail sx-backend-error">
              {formError}
            </p>
          )}
          <div className="sx-actions">
            <button
              type="button"
              className="sx-button"
              onClick={() => {
                setFormError(null);
                setAdding(false);
              }}
            >
              {t("Cancel", "Отмена")}
            </button>
            <button type="submit" className="sx-button sx-primary">
              {t("Save backend", "Сохранить бэкенд")}
            </button>
          </div>
        </form>
      )}
    </section>
  );
}
