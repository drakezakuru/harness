import Icon, { type IconName } from "../components/icons";
import type { CycleBudget } from "../cycle/types";
import { useI18n } from "../i18n";
import MenuPopover, { type MenuEntry } from "./MenuPopover";
import {
  DEADLINE_PRESETS,
  budgetLabel,
  customBudget,
  modeRisk,
  type AccessMode,
  type DeadlineUnit,
} from "./feedModel";

export const MODE_ICON: Record<AccessMode, IconName> = {
  plan: "bulb",
  careful: "shield",
  smart: "shieldok",
  ultra: "shield",
};

export function ProjectPicker({
  folders,
  folderId,
  folderName,
  open,
  onToggle,
  onClose,
  onSelectFolder,
  onChooseFolder,
}: {
  folders: readonly { id: string; name: string }[];
  folderId: string | null | undefined;
  folderName: string | undefined;
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  onSelectFolder: (id: string) => void;
  onChooseFolder: () => void;
}) {
  const { t } = useI18n();
  return (
    <div className="hc-composer-proj">
      {/* Project picker (mock-up `empty`/`access`): the list of projects, «Добавить проект» as a separate + */}
      {folders.length > 0 ? (
        <span className="hc-popover-anchor">
          <button
            type="button"
            className="hc-proj-pick"
            aria-label={t("Select project", "Выбрать проект")}
            aria-haspopup="menu"
            aria-expanded={open}
            onClick={onToggle}
          >
            <Icon name="folder" size={14} />
            <span className="hc-folder" title={folderName}>{folderName || t("Choose folder", "Выбрать папку")}</span>
            <Icon name="chev" size={13} />
          </button>
          {open && (
            <MenuPopover<string>
              label={t("Projects", "Проекты")}
              className="hc-popover-up hc-mode-menu"
              entries={folders.map((f) => ({ id: f.id, label: f.name, checked: f.id === folderId }))}
              onPick={onSelectFolder}
              onClose={onClose}
            />
          )}
        </span>
      ) : (
        <button
          type="button"
          className="hc-proj-pick"
          aria-label={t("Select project", "Выбрать проект")}
          onClick={onChooseFolder}
        >
          <Icon name="folder" size={14} />
          <span className="hc-folder" title={folderName}>{folderName || t("Choose folder", "Выбрать папку")}</span>
          <Icon name="chev" size={13} />
        </button>
      )}
      <button
        type="button"
        className="sq-icon-btn hc-proj-add"
        aria-label={t("Add project", "Добавить проект")}
        title={t("Add project", "Добавить проект")}
        onClick={onChooseFolder}
      >
        <Icon name="plus" size={14} />
      </button>
    </div>
  );
}

export function AccessModeChip({
  accessMode,
  modeText,
  narrow,
  open,
  disabled,
  entries,
  onToggle,
  onPick,
  onClose,
}: {
  accessMode: AccessMode;
  modeText: string;
  narrow: boolean;
  open: boolean;
  disabled: boolean;
  entries: MenuEntry<AccessMode>[];
  onToggle: () => void;
  onPick: (id: AccessMode) => void;
  onClose: () => void;
}) {
  const { t } = useI18n();
  return (
    <div className="hc-popover-anchor">
      <button
        type="button"
        className="sq-chip hc-chip-mode"
        data-risk={modeRisk(accessMode)}
        data-mode={accessMode}
        aria-label={t(`Access mode: ${modeText}`, `Режим доступа: ${modeText}`)}
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        title={t(`${modeText} (Ctrl+Shift+M)`, `${modeText} (Ctrl+Shift+M)`)}
        onClick={onToggle}
      >
        <Icon name={MODE_ICON[accessMode]} />
        {!narrow && <span className="hc-chip-text">{modeText}</span>}
        <Icon name="chev" size={14} />
      </button>
      {open && (
        <MenuPopover
          label={t("Access mode", "Режим доступа")}
          className="hc-popover-up hc-mode-menu"
          width={320}
          entries={entries}
          onPick={onPick}
          onClose={onClose}
          footer={<><hr className="sq-menu-sep" /><div className="sq-menu-hint">{t("Ctrl+Shift+M — switch mode", "Ctrl+Shift+M — переключить режим")}</div></>}
        />
      )}
    </div>
  );
}

export function DeadlineChip({
  budget,
  narrow,
  open,
  entries,
  customOpen,
  customAmount,
  customUnit,
  onToggle,
  onSetBudget,
  onClose,
  onSetCustomOpen,
  onSetCustomAmount,
  onSetCustomUnit,
}: {
  budget: CycleBudget;
  narrow: boolean;
  open: boolean;
  entries: MenuEntry<string>[];
  customOpen: boolean;
  customAmount: string;
  customUnit: DeadlineUnit;
  onToggle: () => void;
  onSetBudget: (next: CycleBudget) => void;
  onClose: () => void;
  onSetCustomOpen: (open: boolean) => void;
  onSetCustomAmount: (amount: string) => void;
  onSetCustomUnit: (unit: DeadlineUnit) => void;
}) {
  const { language, t } = useI18n();
  const label = budgetLabel(budget, language);
  return (
    <div className="hc-popover-anchor">
      <button
        type="button"
        className="sq-chip hc-chip-deadline"
        aria-label={t(`Deadline: ${label}`, `Срок: ${label}`)}
        aria-haspopup="menu"
        aria-expanded={open}
        title={t(`Deadline: ${label}`, `Срок: ${label}`)}
        onClick={onToggle}
      >
        <Icon name="clock" />
        {!narrow && <span className="hc-chip-text">{label}</span>}
      </button>
      {open && (
        <MenuPopover
          label={t("Deadline", "Срок")}
          className="hc-popover-up hc-deadline-menu"
          width={230}
          entries={entries}
          onPick={(id) => {
            const found = DEADLINE_PRESETS.find((p) => p.id === id);
            if (found) { onSetBudget(found.budget); onSetCustomOpen(false); onClose(); }
          }}
          onClose={onClose}
          footer={
            <>
              <hr className="sq-menu-sep" />
              {!customOpen ? (
                <button type="button" className="sq-menu-item" onClick={() => onSetCustomOpen(true)}>
                  <small>{t("Custom limit…", "Свой срок…")}</small>
                </button>
              ) : (
                <form
                  className="hc-custom-deadline"
                  onSubmit={(e) => {
                    e.preventDefault();
                    const next = customBudget(Number(customAmount), customUnit);
                    if (next) { onSetBudget(next); onSetCustomAmount(""); onSetCustomOpen(false); onClose(); }
                  }}
                >
                  <input
                    type="number"
                    min={1}
                    max={customUnit === "steps" ? 10_000 : customUnit === "hours" ? 24 : 1440}
                    aria-label={t("Custom limit value", "Значение срока")}
                    placeholder="45"
                    value={customAmount}
                    onChange={(e) => onSetCustomAmount(e.target.value)}
                  />
                  <select aria-label={t("Custom limit unit", "Единица срока")} value={customUnit} onChange={(e) => onSetCustomUnit(e.target.value as DeadlineUnit)}>
                    <option value="minutes">{t("min", "мин")}</option>
                    <option value="hours">{t("h", "ч")}</option>
                    <option value="steps">{t("steps", "шаги")}</option>
                  </select>
                  <button type="submit" className="sq-btn sq-btn-p hc-custom-apply" disabled={!customBudget(Number(customAmount), customUnit)}>
                    {t("Apply", "Применить")}
                  </button>
                </form>
              )}
            </>
          }
        />
      )}
    </div>
  );
}
