import { useId } from "react";
import { ChartColumn, ReceiptText } from "lucide-react";
import { useI18n } from "../i18n";
import { useStudio } from "../studio";

const messagePlurals = new Intl.PluralRules("ru");

export default function UsageBudgetSection() {
  const { threads, folders } = useStudio();
  const { t } = useI18n();
  const id = useId();
  function messageCount(count: number) {
    const form = messagePlurals.select(count);
    const unit = t(count === 1 ? "message" : "messages", form === "one" ? "сообщение" : form === "few" ? "сообщения" : "сообщений");
    return `${count} ${unit}`;
  }
  const counts = threads.map(thread => ({ id: thread.id, title: thread.title, count: thread.messages.length }));
  const total = counts.reduce((sum, item) => sum + item.count, 0);
  const shown = counts.sort((a, b) => b.count - a.count).slice(0, 5);
  const peak = shown[0]?.count || 1;
  return <>
    <h4 className="ss-subtitle">{t("Local activity", "Локальные счётчики")}</h4>
    <dl className="ss-metrics">
      <div><dt>{t("Conversations", "Диалоги")}</dt><dd>{threads.length}</dd></div>
      <div><dt>{t("Messages", "Сообщения")}</dt><dd>{total}</dd></div>
      <div><dt>{t("Folders", "Папки")}</dt><dd>{folders.length}</dd></div>
    </dl>
    <div className="ss-card ss-chart">
      <h4 id={id}><ChartColumn size={17} aria-hidden="true" />{t("Messages by conversation", "Сообщения по диалогам")}</h4>
      {shown.length > 0
        ? <><p className="ss-detail">{t("Up to five conversations with the most messages.", "До пяти диалогов с наибольшим числом сообщений.")}</p>
          <ul aria-labelledby={id}>
            {shown.map(row => <li key={row.id}>
              <span className="ss-chart-name">{row.title || t("Untitled", "Без названия")}</span><span className="ss-number">{messageCount(row.count)}</span>
              <span className="ss-chart-track" aria-hidden="true"><i style={{ width: `${row.count / peak * 100}%` }} /></span>
            </li>)}
          </ul></>
        : <p className="ss-detail">{t("No conversations yet. Message counts for each conversation will appear here.", "Диалогов пока нет. Здесь появится число сообщений в каждом из них.")}</p>}
    </div>
    <div className="ss-note"><ReceiptText size={18} aria-hidden="true" /><div>
      <h4>{t("Costs are not tracked", "Расходы не подсчитываются")}</h4><p>{t("Token usage, billing, and provider budgets are not connected. The counts above do not represent costs.", "Данные о токенах, оплате и бюджетах провайдеров не подключены. Счётчики выше не отражают стоимость.")}</p>
    </div></div>
  </>;
}
