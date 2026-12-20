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
    <div className="sx-card sx-s-row sx-language">
      <div>
        <label className="sx-field-name" htmlFor={`${id}-language`}>{t("Interface language", "Язык интерфейса")}</label>
        <p className="sx-detail" id={`${id}-language-hint`}>{t("Changes the interface, not your content.", "Меняет только интерфейс, а не ваши данные.")}</p>
      </div>
      <select id={`${id}-language`} className="sx-s-input" value={language} aria-describedby={`${id}-language-hint`}
        onChange={event => { const value = event.currentTarget.value; if (value === "en" || value === "ru") setLanguage(value); }}>
        <option lang="en" value="en">English</option>
        <option lang="ru" value="ru">Русский</option>
      </select>
    </div>
    <fieldset className="sx-theme-set">
      <legend className="sx-subtitle">{t("Theme", "Тема")}</legend>
      <div className="sx-theme-grid">
        {themes.map(([value, en, ru]) => <label className="sx-theme-choice" key={value}>
          <input type="radio" name={`${id}-theme`} value={value} checked={theme === value} onChange={() => setTheme(value)} />
          <span className="sx-sample" data-theme={value === "system" ? undefined : value} aria-hidden="true">
            {value === "system" ? <MonitorCog size={21} /> : <><i className="sx-sample-rail" /><i className="sx-sample-lines" /></>}
          </span>
          <span className="sx-choice-name">{t(en, ru)}{theme === value && <Check size={13} aria-hidden="true" />}</span>
        </label>)}
      </div>
    </fieldset>
    <h4 className="sx-subtitle">{t("Typography", "Типографика")}</h4>
    <div className="sx-card">
      {([
        ["ui", t("Interface font size", "Шрифт интерфейса"), fontSize, setFontSize, Type],
        ["code", t("Code font size", "Шрифт кода"), codeFontSize, setCodeFontSize, Code2],
      ] as const).map(([key, label, value, set, Icon]) => <div className="sx-font-row" key={key}>
        <label htmlFor={`${id}-${key}`}><Icon size={16} aria-hidden="true" />{label}</label>
        <div className="sx-range">
          <input id={`${id}-${key}`} type="range" min={12} max={18} step={1} value={value}
            aria-valuetext={t(`${value} pixels`, `${value} пикселей`)} onChange={event => set(event.currentTarget.valueAsNumber)} />
          <span className="sx-number" aria-hidden="true">{value} px</span>
        </div>
      </div>)}
    </div>
    <section className="sx-preview" aria-label={t("Font sample", "Образец шрифтов")}>
      <div className="sx-kicker">{t("Preview", "Предпросмотр")}</div>
      <p style={{ fontSize }}>{t("Conversation text in the workspace", "Текст диалога в рабочей области")}</p>
      <code style={{ fontSize: codeFontSize }}><span>const</span> studio = <span>"local"</span>;</code>
    </section>
  </>;
}
