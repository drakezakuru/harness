import { useId } from "react";
import { Check, Code2, MonitorCog, Type } from "lucide-react";
import { useI18n } from "../i18n";
import { useStudio } from "../studio";

const themes = [
  ["system", "System", "Системная"], ["zai-dark", "Zai Dark", "Тёмная Zai"], ["dark", "Dark", "Тёмная"],
  ["light", "Light", "Светлая"], ["zai-light", "Zai Light", "Светлая Zai"],
] as const;

export default function AppearanceSection() {
  const { language, setLanguage, t } = useI18n();
  const { theme, setTheme, fontSize, codeFontSize, setFontSize, setCodeFontSize } = useStudio();
  const id = useId();
  return <>
    <div className="ss-card ss-row ss-language">
      <div>
        <label className="ss-field-name" htmlFor={`${id}-language`}>{t("Interface language", "Язык интерфейса")}</label>
        <p className="ss-detail" id={`${id}-language-hint`}>{t("Changes the interface, not your content.", "Меняет только интерфейс, а не ваши данные.")}</p>
      </div>
      <select id={`${id}-language`} className="ss-input" value={language} aria-describedby={`${id}-language-hint`}
        onChange={event => { const value = event.currentTarget.value; if (value === "en" || value === "ru") setLanguage(value); }}>
        <option lang="en" value="en">English</option>
        <option lang="ru" value="ru">Русский</option>
      </select>
    </div>
    <fieldset className="ss-theme-set">
      <legend className="ss-subtitle">{t("Theme", "Тема")}</legend>
      <div className="ss-theme-grid">
        {themes.map(([value, en, ru]) => <label className="ss-theme-choice" key={value}>
          <input type="radio" name={`${id}-theme`} value={value} checked={theme === value} onChange={() => setTheme(value)} />
          <span className="ss-sample" data-theme={value === "system" ? undefined : value} aria-hidden="true">
            {value === "system" ? <MonitorCog size={21} /> : <><i className="ss-sample-rail" /><i className="ss-sample-lines" /></>}
          </span>
          <span className="ss-choice-name">{t(en, ru)}{theme === value && <Check size={13} aria-hidden="true" />}</span>
        </label>)}
      </div>
    </fieldset>
    <h4 className="ss-subtitle">{t("Typography", "Типографика")}</h4>
    <div className="ss-card">
      {([
        ["ui", t("Interface font size", "Шрифт интерфейса"), fontSize, setFontSize, Type],
        ["code", t("Code font size", "Шрифт кода"), codeFontSize, setCodeFontSize, Code2],
      ] as const).map(([key, label, value, set, Icon]) => <div className="ss-font-row" key={key}>
        <label htmlFor={`${id}-${key}`}><Icon size={16} aria-hidden="true" />{label}</label>
        <div className="ss-range">
          <input id={`${id}-${key}`} type="range" min={12} max={18} step={1} value={value}
            aria-valuetext={t(`${value} pixels`, `${value} пикселей`)} onChange={event => set(event.currentTarget.valueAsNumber)} />
          <span className="ss-number" aria-hidden="true">{value} px</span>
        </div>
      </div>)}
    </div>
    <section className="ss-preview" aria-label={t("Font sample", "Образец шрифтов")}>
      <div className="ss-kicker">{t("Preview", "Предпросмотр")}</div>
      <p style={{ fontSize }}>{t("Conversation text in the workspace", "Текст диалога в рабочей области")}</p>
      <code style={{ fontSize: codeFontSize }}><span>const</span> studio = <span>"local"</span>;</code>
    </section>
  </>;
}
