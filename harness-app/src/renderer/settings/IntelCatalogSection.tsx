// «Источники и каталог» (0.1.4.5 pages `intel`/`catalog`, kept in the 0.1.4.6 settings grid): the local studio
// has no feeds, findings or server operation list and never requests them. Honest empty state, nothing hidden.
import { useI18n } from "../i18n";
import { Icon } from "./ui/icons";

export default function IntelCatalogSection({ section }: { section: "intel" | "catalog" }) {
  const { t } = useI18n();
  const catalog = section === "catalog";
  return (
    <div className="ss-empty sx-empty-state" data-section={section}>
      <span className="ss-empty-icon" aria-hidden="true"><Icon name={catalog ? "book" : "layers"} size={22} /></span>
      <h4>{catalog ? t("Catalog not connected", "Каталог не подключён") : t("No sources connected", "Источники не подключены")}</h4>
      <p>{catalog
        ? t("The local studio has no list of server operations. It does not request the catalog.", "В локальной студии нет списка серверных операций. Каталог не запрашивается.")
        : t("No sources for feeds or findings are available in this version. The studio does not contact external services.", "В этой версии нет источников находок и лент. Студия не обращается к внешним сервисам.")}</p>
    </div>
  );
}
