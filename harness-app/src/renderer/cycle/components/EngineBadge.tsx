import { ShieldAlert, Cpu } from "lucide-react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";

export default function EngineBadge() {
  const { engineMode, networkPolicy } = useCycle();
  const { t } = useI18n();
  return (
    <div className="cy-badges" aria-label={t("Engine and network status", "Статус движка и сети")}>
      <span className="badge" data-engine={engineMode}>
        <Cpu size={12} aria-hidden="true" />{" "}
        {engineMode === "fake" ? t("Fake core", "Фейковое ядро") : t("Local engine", "Локальный движок")}
      </span>
      <span className="badge" data-network={networkPolicy}>
        <ShieldAlert size={12} aria-hidden="true" />{" "}
        {networkPolicy === "denied"
          ? t("Network: denied", "Сеть: запрещена")
          : t("Network: gate", "Сеть: по запросу")}
      </span>
    </div>
  );
}
