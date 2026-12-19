import Icon from "../components/icons";
import { localModelLabel, useI18n } from "../i18n";

export interface ComposerProfile {
  id: string;
  label: string;
  url: string;
  kind: "local" | "remote" | string;
}

export function ComposerModelPopover({
  model,
  profiles,
  activeProfileId,
  filteredModels,
  modelQuery,
  onSelectProfile,
  onQueryChange,
  onPickModel,
  onManageModels,
}: {
  model: string | null | undefined;
  profiles: readonly ComposerProfile[];
  activeProfileId: string;
  filteredModels: readonly string[];
  modelQuery: string;
  onSelectProfile: (id: string) => void;
  onQueryChange: (query: string) => void;
  onPickModel: (name: string) => void;
  onManageModels: () => void;
}) {
  const { t } = useI18n();
  return (
    <div className="sq-popover hc-popover-up hc-model-popover" role="dialog" aria-label={t("Select model", "Выбор модели")}>
      <div className="hc-model-cols">
        <div className="hc-model-profiles" role="listbox" aria-label={t("Profiles", "Профили")}>
          {profiles.map((p) => (
            <button
              key={p.id}
              type="button"
              role="option"
              aria-selected={p.id === activeProfileId}
              className="sq-menu-item hc-model-profile-row"
              onClick={() => onSelectProfile(p.id)}
            >
              <Icon name="layers" />
              <span><b>{p.label}</b></span>
              <span className="sq-tag">{p.kind === "local" ? t("Local", "Локальный") : "API"}</span>
            </button>
          ))}
          <hr className="sq-menu-sep" />
          <button
            type="button"
            className="sq-menu-item hc-model-manage"
            onClick={onManageModels}
          >
            <Icon name="gear" />
            <span><small>{t("Manage models…", "Настроить модели…")}</small></span>
          </button>
        </div>
        <div className="hc-model-list-col">
          <div className="hc-model-search">
            <Icon name="search" size={14} />
            <input
              type="search"
              aria-label={t("Search models…", "Поиск моделей…")}
              placeholder={t("Search models…", "Поиск моделей…")}
              value={modelQuery}
              onChange={(e) => onQueryChange(e.target.value)}
            />
          </div>
          <div className="hc-model-items" role="listbox" aria-label={t("Models", "Модели")}>
            {filteredModels.map((name) => (
              <button
                key={name}
                type="button"
                role="option"
                aria-selected={name === model}
                className="sq-menu-item"
                onClick={() => onPickModel(name)}
              >
                <span><b>{localModelLabel(name, t)}</b></span>
                {name === model && <span className="sq-menu-check" aria-hidden="true"><Icon name="check" /></span>}
              </button>
            ))}
            {filteredModels.length === 0 && <p className="hc-model-empty">{t("No models found", "Модели не найдены")}</p>}
          </div>
        </div>
      </div>
    </div>
  );
}
