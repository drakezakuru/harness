import { useEffect, useRef } from "react";
import Icon from "../components/icons";
import { localModelLabel, useI18n } from "../i18n";

export type ReasoningEffort = "low" | "medium" | "high";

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
  favorites = [],
  recent = [],
  reasoningEffort = "medium",
  onToggleFavorite,
  onChangeEffort,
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
  favorites?: readonly string[];
  recent?: readonly string[];
  reasoningEffort?: ReasoningEffort;
  onToggleFavorite?: (name: string) => void;
  onChangeEffort?: (effort: ReasoningEffort) => void;
  onSelectProfile: (id: string) => void;
  onQueryChange: (query: string) => void;
  onPickModel: (name: string) => void;
  onManageModels: () => void;
}) {
  const { t } = useI18n();
  const card = useRef<HTMLDivElement>(null);
  // Opening the picker moves focus into its container (no trap); dismissal is handled by Composer.
  useEffect(() => {
    card.current?.focus({ preventScroll: true });
  }, []);
  const favSet = new Set(favorites);
  const favModels = filteredModels.filter((m) => favSet.has(m));
  const recentModels = recent.filter((m) => filteredModels.includes(m) && !favSet.has(m));
  const catalogModels = filteredModels.filter((m) => !favSet.has(m) && !recentModels.includes(m));

  const renderRow = (name: string) => (
    <div key={name} className="hc-model-row">
      <button
        type="button"
        role="option"
        aria-selected={name === model}
        className="sq-menu-item"
        onClick={() => onPickModel(name)}
      >
        <span><b>{localModelLabel(name, t)}</b></span>
        {name === model && <span className="sq-menu-check" aria-hidden="true"><Icon name="check" /></span>}
      </button>
      {onToggleFavorite && (
        <button
          type="button"
          className="hc-model-fav"
          aria-pressed={favSet.has(name)}
          aria-label={favSet.has(name) ? t("Remove from favorites", "Убрать из избранного") : t("Add to favorites", "В избранное")}
          onClick={() => onToggleFavorite(name)}
        >
          {favSet.has(name) ? "★" : "☆"}
        </button>
      )}
    </div>
  );

  return (
    <div ref={card} className="sq-popover hc-popover-up hc-model-popover" role="dialog" aria-label={t("Select model", "Выбор модели")} tabIndex={-1}>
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
          {onChangeEffort && (
            <div className="hc-effort-group" role="group" aria-label={t("Reasoning effort", "Глубина рассуждения")}>
              {(["low", "medium", "high"] as const).map((eff) => (
                <button
                  key={eff}
                  type="button"
                  className={`sq-tag${reasoningEffort === eff ? " is-active" : ""}`}
                  aria-pressed={reasoningEffort === eff}
                  onClick={() => onChangeEffort(eff)}
                >
                  {eff}
                </button>
              ))}
            </div>
          )}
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
            {favModels.length > 0 && (
              <div className="hc-model-group" aria-label={t("Favorites", "Избранные")}>
                <small className="hc-model-group-label">{t("Favorites", "Избранные")}</small>
                {favModels.map(renderRow)}
              </div>
            )}
            {recentModels.length > 0 && (
              <div className="hc-model-group" aria-label={t("Recent", "Недавние")}>
                <small className="hc-model-group-label">{t("Recent", "Недавние")}</small>
                {recentModels.map(renderRow)}
              </div>
            )}
            {catalogModels.length > 0 && (
              <div className="hc-model-group" aria-label={t("Catalog", "Каталог")}>
                {(favModels.length > 0 || recentModels.length > 0) && (
                  <small className="hc-model-group-label">{t("Catalog", "Каталог")}</small>
                )}
                {catalogModels.map(renderRow)}
              </div>
            )}
            {filteredModels.length === 0 && <p className="hc-model-empty">{t("No models found", "Модели не найдены")}</p>}
          </div>
        </div>
      </div>
    </div>
  );
}
