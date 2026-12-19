// «Источники и каталог» (0.1.4.5 pages `intel`/`catalog`, kept in the 0.1.4.6 settings grid): the local studio
// has no feeds, findings or server operation list and never requests them. Honest empty state, nothing hidden.
import { useMessage } from "../i18n";
import Icon from "../components/icons";
import type { MessageKey } from "../i18n";

export default function IntelCatalogSection({ section }: { section: "intel" | "catalog" }) {
  const msg = useMessage();
  const catalog = section === "catalog";
  const title: MessageKey = catalog ? "settings.intel.catalogTitle" : "settings.intel.sourcesTitle";
  const text: MessageKey = catalog ? "settings.intel.catalogText" : "settings.intel.sourcesText";
  return (
    <div className="ss-empty sx-empty-state" data-section={section}>
      <span className="ss-empty-icon" aria-hidden="true"><Icon name={catalog ? "book" : "layers"} size={22} /></span>
      <h4>{msg(title)}</h4>
      <p>{msg(text)}</p>
    </div>
  );
}
