import { BookOpen, Layers } from "lucide-react";
import { useI18n } from "../i18n";

export default function IntelCatalogSection({ section }: { section: "intel" | "catalog" }) {
  const { t } = useI18n();
  const catalog = section === "catalog";
  const Icon = catalog ? BookOpen : Layers;
  return <div className="ss-empty">
    <span className="ss-empty-icon"><Icon size={22} aria-hidden="true" /></span>
    <h4>{catalog ? t("Catalog not connected", "Каталог не подключён") : t("No sources connected", "Источники не подключены")}</h4>
    <p>{catalog
      ? t("The local studio has no list of server operations. It does not request the catalog.", "В локальной студии нет списка серверных операций. Каталог не запрашивается.")
      : t("No sources for feeds or findings are available in this version. The studio does not contact external services.", "В этой версии нет источников находок и лент. Студия не обращается к внешним сервисам.")}</p>
  </div>;
}
