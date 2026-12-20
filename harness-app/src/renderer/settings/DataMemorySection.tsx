import { useState } from "react";
import { useI18n } from "../i18n";
import { displayError, SettingsInventoryStatus, useSettingsItems, type NativeSettingsScope } from "./nativeSettings";
import NodesOpsSection from "./NodesOpsSection";

export interface MemoryFact {
  id: string;
  key: string;
  value: string;
  quote: string;
  sourcePath: string;
}

const INITIAL_FACTS: MemoryFact[] = [
  {
    id: "fact-1",
    key: "test-runner",
    value: "Use pytest inside .venv for Python backend checks.",
    quote: ".venv/bin/pytest",
    sourcePath: "pyproject.toml",
  },
];

export default function DataMemorySection({
  onExportDiagnostics, scope, part,
}: {
  scope?: NativeSettingsScope;
  /** 0.1.4.6 settings grid: «Память» shows facts, «Узлы и диагностика» shows the bundle and local diagnostics. */
  part?: "memory" | "diagnostics";
  onExportDiagnostics?: () => Promise<void> | void;
}) {
  const { t } = useI18n();
  const [demoFacts, setFacts] = useState<MemoryFact[]>(INITIAL_FACTS);
  const inventory = useSettingsItems(scope, "data-memory", demoFacts);
  const facts = inventory.items;
  const [diagStatus, setDiagStatus] = useState<string | null>(null);

  const [diagError, setDiagError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function exportDiagnostics() {
    if (busy) return;
    setBusy(true); setDiagStatus(null); setDiagError(null);
    try {
      if (scope) {
        const frame = await scope.client.confirmedFrame("diagnostics.bundle", {}, scope.folderId ?? undefined);
        if (frame === null) return;
        if (frame.redacted !== true || typeof frame.id !== "string") throw new Error("Invalid diagnostics bundle response.");
        const size = typeof frame.sizeBytes === "number" ? ` · ${frame.sizeBytes} B` : "";
        setDiagStatus(t(`Redacted diagnostics bundle ready: ${frame.id}${size}.`, `Очищенный пакет диагностики готов: ${frame.id}${size}.`));
      } else {
        await onExportDiagnostics?.();
        setDiagStatus(t("Redacted diagnostics bundle ready (0600, no secrets/CLI path).", "Очищенный пакет диагностики готов (0600, без секретов и пути CLI)."));
      }
    } catch (err) { setDiagError(displayError(err)); }
    finally { setBusy(false); }
  }

  return (
    <div className="sx-stack">
      {part !== "diagnostics" && <>
      <h4 className="sx-subtitle">{t("Project Memory", "Память проекта")}</h4>
      <p className="sx-detail">
        {t(
          "Quote-verified facts from facts.json (0600), frozen at turn start inside <untrusted_content>.",
          "Подтверждённые цитатой факты из facts.json (0600), замороженные на ход в <untrusted_content>.",
        )}
      </p>
      <div className="sx-card sx-stack">
        {scope && <SettingsInventoryStatus {...inventory} empty={!facts.length} />}
        {!scope && facts.length === 0 ? (
          <p className="sx-detail">{t("No project memory facts saved.", "Фактов памяти проекта пока нет.")}</p>
        ) : (
          facts.map((fact) => (
            <div key={fact.id} className="sx-s-row">
              <div>
                <strong>{fact.key}</strong> · <small>{fact.sourcePath}</small>
                <p className="sx-detail">{fact.value}</p>
              </div>
              {!scope && <button
                type="button"
                className="sx-button"
                onClick={() => setFacts((prev) => prev.filter((f) => f.id !== fact.id))}
              >
                {t("Remove", "Удалить")}
              </button>}
            </div>
          ))
        )}
      </div>
      </>}

      {part !== "memory" && <>
      <h4 className="sx-subtitle">{t("Diagnostics & Export", "Диагностика и экспорт")}</h4>
      <div className="sx-s-row sx-card">
        <button
          type="button"
          className="sx-button"
          onClick={() => void exportDiagnostics()}
          disabled={busy}
        >
          {t("Create diagnostics bundle", "Создать пакет диагностики")}
        </button>
        {diagError && <span role="alert">{diagError}</span>}
        {diagStatus && <span role="status">{diagStatus}</span>}
      </div>

      <NodesOpsSection />
      </>}
    </div>
  );
}
