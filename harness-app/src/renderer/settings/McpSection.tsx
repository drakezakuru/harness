import { useState } from "react";
import { useI18n } from "../i18n";
import { displayError, SettingsInventoryStatus, useSettingsItems, type NativeSettingsScope } from "./nativeSettings";

export interface McpServerRow {
  name: string;
  transport: "stdio" | "http";
  endpoint: string;
  trusted: boolean;
}

const DEFAULT_SERVERS: McpServerRow[] = [
  { name: "docs-local", transport: "stdio", endpoint: "local-mcp-docs", trusted: false },
];

export default function McpSection({
  onTestConnection, scope,
}: {
  scope?: NativeSettingsScope;
  onTestConnection?: (serverName: string) => Promise<string> | string;
}) {
  const { t } = useI18n();
  const [demoServers, setServers] = useState<McpServerRow[]>(DEFAULT_SERVERS);
  const inventory = useSettingsItems(scope, "mcp", demoServers);
  const servers = inventory.items.filter(server => server.transport === "stdio");
  const probes = Array.isArray(inventory.frame?.probes) ? inventory.frame.probes.filter(
    (item): item is { name: string; endpoint: string; mode: "probe_only" } =>
      item !== null && typeof item === "object" && item.mode === "probe_only" && typeof item.name === "string" && typeof item.endpoint === "string",
  ) : [];
  const [status, setStatus] = useState<string | null>(null);

  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function testServer(name: string) {
    if (busy) return;
    setError(null); setStatus(null);
    if (scope?.folderId) {
      setBusy(true);
      try {
        const result = await scope.client.confirmedFrame("mcp.testConnection", { serverName: name }, scope.folderId);
        if (result?.mode === "probe_only" && result.status === "probe_succeeded") setStatus(t(`MCP ${name}: initialize responded. No MCP tools were run.`, `MCP ${name}: получен ответ на initialize. Инструменты MCP не запускались.`));
        else if (result?.mode === "probe_only") setStatus(t(`MCP ${name}: connectivity probe failed. No MCP tools were run.`, `MCP ${name}: проверка подключения не удалась. Инструменты MCP не запускались.`));
        else if (result) setStatus(t(`MCP ${name}: ${String(result.status ?? "unknown")}.`, `MCP ${name}: ${String(result.status ?? "неизвестно")}.`));
      } catch (err) { setError(displayError(err)); }
      finally { setBusy(false); }
      return;
    }
    if (onTestConnection) {
      const msg = await onTestConnection(name);
      setStatus(msg);
      return;
    }
    setStatus(t(`MCP ${name}: blocked by default-deny network policy until confirmed.`, `MCP ${name}: заблокирован политикой default-deny до подтверждения.`));
  }

  return (
    <div className="ss-stack">
      <p className="ss-detail">
        {t(
          "Only stdio can run MCP tools; HTTP checks connectivity only. MCP tools are blocked in read-only mode and while waiting for plan approval.",
          "Инструменты MCP работают только через stdio; HTTP используется только для проверки подключения. В режиме чтения и до утверждения плана инструменты заблокированы.",
        )}
      </p>
      <div className="ss-card ss-stack">
        {scope && <SettingsInventoryStatus {...inventory} empty={!servers.length} />}
        {servers.map((srv) => (
          <div key={srv.name} className="ss-row">
            <div>
              <strong>{srv.name}</strong> ({srv.transport})
              <p className="ss-detail">{srv.endpoint}</p>
            </div>
            <div className="ss-row">
              {scope ? <span className="ss-tag">{srv.trusted ? t("Trusted", "Доверен") : t("Not trusted", "Нет доверия")}</span> : <button
                type="button"
                className="ss-button"
                onClick={() =>
                  setServers((prev) => prev.map((s) => (s.name === srv.name ? { ...s, trusted: !s.trusted } : s)))
                }
              >
                {srv.trusted ? t("Enabled", "Включён") : t("Enable", "Включить")}
              </button>}
              {!scope && onTestConnection && <button type="button" className="ss-button" disabled={busy} onClick={() => void testServer(srv.name)}>
                {t("Test connection", "Проверить подключение")}
              </button>}
            </div>
          </div>
        ))}
      </div>
      {probes.length > 0 && <div className="ss-card ss-stack">
        <h4 className="ss-subtitle">{t("HTTP connectivity probes (probe only)", "HTTP: только проверка подключения")}</h4>
        {probes.map(probe => <div key={probe.name} className="ss-row">
          <div><strong>{probe.name}</strong><p className="ss-detail">{probe.endpoint}</p></div>
          <button type="button" className="ss-button" disabled={busy} onClick={() => void testServer(probe.name)}>
            {t(`Probe connection: ${probe.name}`, `Проверить доступность: ${probe.name}`)}
          </button>
        </div>)}
      </div>}
      {error && <p role="alert">{error}</p>}
      {status && (
        <p role="status" className="ss-detail">
          {status}
        </p>
      )}
    </div>
  );
}
