import { useId, useState } from "react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import { contextXrayFacts } from "../context-xray";

import "./context-xray.css";

/**
 * S134-28: informational view of what the run holds and what the model last saw.
 * No progress bar, no percentage, no threshold: context capacity is not a budget.
 */
export default function ContextXray() {
  const { activeCycle, engineMode } = useCycle();
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [showAllActions, setShowAllActions] = useState(false);
  const bodyId = useId();
  if (!activeCycle) return null;

  const facts = contextXrayFacts(activeCycle);
  const shownActions = showAllActions ? facts.actions : facts.actions.slice(0, 8);
  const actions = shownActions.map((item) => `${item.action} ×${item.count}`).join(", ");
  const hiddenActions = Math.max(0, facts.actions.length - 8);
  const usage = facts.usageReported
    ? t(
        `latest request: ${facts.tokensIn} in / ${facts.tokensOut} out tokens`,
        `последний запрос: ${facts.tokensIn} вход / ${facts.tokensOut} выход, токенов`,
      )
    : t("not reported yet", "пока не передавался");

  return (
    <section className="cy-card cy-xray" aria-label={t("Context X-Ray", "Рентген контекста")} data-testid="context-xray">
      <header className="cy-card-head">
        <h3>{t("Context X-Ray", "Рентген контекста")}</h3>
        {engineMode === "fake" && <span className="badge">{t("Demo", "Демо")}</span>}
      </header>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={() => setOpen((value) => !value)}
      >
        {t(
          `${facts.goalChars} chars · ${facts.turns} steps · ${facts.actionCount} actions · ${facts.checks} checks`,
          `${facts.goalChars} симв. · ${facts.turns} шагов · ${facts.actionCount} действий · ${facts.checks} проверок`,
        )}
      </button>

      <div id={bodyId} hidden={!open} className="cy-xray-body">
        <h4>{t("Request composition", "Состав запроса")}</h4>
        <dl>
          <div>
            <dt>{t("Task text", "Текст задачи")}</dt>
            <dd>
              {t(`${facts.goalChars} chars / ${facts.goalWords} words`, `${facts.goalChars} симв. / ${facts.goalWords} слов`)}
            </dd>
          </div>
          <div>
            <dt>{t("Role", "Роль")}</dt>
            <dd>{facts.role}</dd>
          </div>
          <div>
            <dt>{t("Preset", "Пресет")}</dt>
            <dd>{facts.preset}</dd>
          </div>
          <div>
            <dt>{t("Permission", "Права")}</dt>
            <dd>{facts.permission}</dd>
          </div>
          <div>
            <dt>{t("Network", "Сеть")}</dt>
            <dd>{facts.network}</dd>
          </div>
          <div>
            <dt>{t("Plan before edits", "План до правок")}</dt>
            <dd>{facts.planBeforeEdit ? t("yes", "да") : t("no", "нет")}</dd>
          </div>
        </dl>

        <h4>{t("Run contents", "Содержимое прогона")}</h4>
        <dl>
          <div>
            <dt>{t("Steps observed", "Шагов замечено")}</dt>
            <dd>{facts.turns}</dd>
          </div>
          <div>
            <dt>{t("Tool actions", "Действия инструментов")}</dt>
            <dd>
              {actions || t("none yet", "пока нет")}
              {hiddenActions > 0 && (
                <>
                  {" "}
                  <button type="button" className="sq-link-btn" onClick={() => setShowAllActions((v) => !v)}>
                    {showAllActions ? t("Show fewer", "Свернуть") : `+${hiddenActions}`}
                  </button>
                </>
              )}
            </dd>
          </div>
          <div>
            <dt>{t("Stages", "Этапы")}</dt>
            <dd>{facts.stages}</dd>
          </div>
          <div>
            <dt>{t("Findings", "Находки")}</dt>
            <dd>{facts.findings}</dd>
          </div>
          <div>
            <dt>{t("Verification checks", "Проверки")}</dt>
            <dd>{facts.checks}</dd>
          </div>
          <div>
            <dt>{t("Subagents", "Субагенты")}</dt>
            <dd>{facts.subagents}</dd>
          </div>
          <div>
            <dt>{t("Pending owner input", "Ждёт ответа владельца")}</dt>
            <dd>{facts.pending}</dd>
          </div>
        </dl>

        <h4>{t("Session usage", "Расход сессии")}</h4>
        <dl>
          <div>
            <dt>{t("Tokens", "Токены")}</dt>
            <dd data-testid="context-xray-usage">{usage}</dd>
          </div>
          <div>
            <dt>{t("Estimated cost", "Оценка стоимости")}</dt>
            <dd>
              {facts.tracked && facts.usd !== null
                ? `$${facts.usd.toFixed(3)}`
                : t("not tracked", "не отслеживается")}
            </dd>
          </div>
        </dl>

        <p className="cy-xray-note" data-testid="context-xray-window">
          {t(
            "The provider did not report a context window. Sqwidix applies no token limit here; every count on this panel is informational.",
            "Провайдер не сообщил размер контекстного окна. Sqwidix не применяет здесь лимит токенов; все числа на панели — справочные.",
          )}
        </p>
      </div>
    </section>
  );
}
