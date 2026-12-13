import { useState, type FormEvent } from "react";
import { Plus, Trash2 } from "lucide-react";
import { useI18n } from "../i18n";
import { useOptionalStudio } from "../studio";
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
  const studio = useOptionalStudio();
  const backends = studio?.backends;
  const useBackendScope = Boolean(backends && (!scope || backends.activeBackendId !== "local"));

  const [demoServers, setServers] = useState<McpServerRow[]>(DEFAULT_SERVERS);
  const inventory = useSettingsItems(useBackendScope ? undefined : scope, "mcp", demoServers);
  const scopedItems = useBackendScope ? backends!.activeScope.mcp : inventory.items;
  const servers = scopedItems.filter((server) => server.transport === "stdio");
  const scopedHttp = useBackendScope ? scopedItems.filter((server) => server.transport === "http") : [];

  const probes = !useBackendScope && Array.isArray(inventory.frame?.probes)
    ? inventory.frame.probes.filter(
      (item): item is { name: string; endpoint: string; mode: "probe_only" } =>
        item !== null && typeof item === "object" && item.mode === "probe_only" && typeof item.name === "string" && typeof item.endpoint === "string",
    )
    : [];

  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const [newName, setNewName] = useState("");
  const [newTransport, setNewTransport] = useState<"stdio" | "http">("stdio");
  const [newEndpoint, setNewEndpoint] = useState("");

  async function testServer(name: string) {
    if (busy) return;
    setError(null);
    setStatus(null);
    if (scope?.folderId && !useBackendScope) {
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

  function toggleTrusted(serverName: string) {
    if (useBackendScope && backends) {
      backends.toggleScopedMcpTrusted(serverName);
      return;
    }
    setServers((prev) => prev.map((s) => (s.name === serverName ? { ...s, trusted: !s.trusted } : s)));
  }

  function handleAddServer(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!backends) return;
    const ok = backends.addScopedMcpServer({
      name: newName,
      transport: newTransport,
      endpoint: newEndpoint,
      trusted: false,
    });
    if (ok) {
      setNewName("");
      setNewEndpoint("");
      setNewTransport("stdio");
    }
  }

  return (
    <div className="ss-stack">
      <p className="ss-detail">
        {t(
          "Only stdio can run MCP tools; HTTP checks connectivity only. MCP tools are blocked in read-only mode and while waiting for plan approval.",
          "Инструменты MCP работают только через stdio; HTTP используется только для проверки подключения. В режиме чтения и до утверждения плана инструменты заблокированы.",
        )}
      </p>
      {useBackendScope && backends && (
        <form className="ss-card ss-stack ss-mcp-form" onSubmit={handleAddServer}>
          <div className="ss-backend-form-grid">
            <label className="ss-backend-field">
              <span>{t("MCP server name", "Имя MCP-сервера")}</span>
              <input
                type="text"
                aria-label={t("MCP server name", "Имя MCP-сервера")}
                className="ss-input"
                placeholder="eu-docs"
                value={newName}
                onChange={(event) => setNewName(event.currentTarget.value)}
              />
            </label>
            <label className="ss-backend-field">
              <span>{t("MCP transport", "Транспорт MCP")}</span>
              <select
                aria-label={t("MCP transport", "Транспорт MCP")}
                className="ss-input"
                value={newTransport}
                onChange={(event) => setNewTransport(event.currentTarget.value === "http" ? "http" : "stdio")}
              >
                <option value="stdio">stdio</option>
                <option value="http">http</option>
              </select>
            </label>
            <label className="ss-backend-field">
              <span>{t("MCP endpoint", "Адрес или команда MCP")}</span>
              <input
                type="text"
                aria-label={t("MCP endpoint", "Адрес или команда MCP")}
                className="ss-input"
                placeholder="remote-mcp-docs"
                value={newEndpoint}
                onChange={(event) => setNewEndpoint(event.currentTarget.value)}
              />
            </label>
          </div>
          <div className="ss-actions">
            <button type="submit" className="ss-button">
              <Plus size={14} aria-hidden="true" />
              {t("Add MCP server", "Добавить MCP-сервер")}
            </button>
          </div>
        </form>
      )}
      <div className="ss-card ss-stack">
        {!useBackendScope && scope && <SettingsInventoryStatus {...inventory} empty={!servers.length} />}
        {servers.map((srv) => (
          <div key={srv.name} className="ss-row">
            <div>
              <strong>{srv.name}</strong> ({srv.transport})
              <p className="ss-detail">{srv.endpoint}</p>
            </div>
            <div className="ss-row">
              {!useBackendScope && scope ? (
                <span className="ss-tag">{srv.trusted ? t("Trusted", "Доверен") : t("Not trusted", "Нет доверия")}</span>
              ) : (
                <button
                  type="button"
                  className="ss-button"
                  onClick={() => toggleTrusted(srv.name)}
                >
                  {srv.trusted ? t("Enabled", "Включён") : t("Enable", "Включить")}
                </button>
              )}
              {useBackendScope && backends && srv.name !== "docs-local" && (
                <button
                  type="button"
                  className="ss-button ss-icon-button"
                  aria-label={t(`Remove MCP ${srv.name}`, `Удалить MCP ${srv.name}`)}
                  onClick={() => backends.removeScopedMcpServer(srv.name)}
                >
                  <Trash2 size={14} aria-hidden="true" />
                </button>
              )}
              {!scope && onTestConnection && <button type="button" className="ss-button" disabled={busy} onClick={() => void testServer(srv.name)}>
                {t("Test connection", "Проверить подключение")}
              </button>}
            </div>
          </div>
        ))}
      </div>
      {scopedHttp.length > 0 && (
        <div className="ss-card ss-stack">
          <h4 className="ss-subtitle">{t("Scoped HTTP MCP endpoints", "HTTP MCP эндпоинты бэкенда")}</h4>
          {scopedHttp.map((srv) => (
            <div key={srv.name} className="ss-row">
              <div>
                <strong>{srv.name}</strong> ({srv.transport})
                <p className="ss-detail">{srv.endpoint}</p>
              </div>
              <div className="ss-row">
                <button
                  type="button"
                  className="ss-button"
                  onClick={() => toggleTrusted(srv.name)}
                >
                  {srv.trusted ? t("Enabled", "Включён") : t("Enable", "Включить")}
                </button>
                {backends && (
                  <button
                    type="button"
                    className="ss-button ss-icon-button"
                    aria-label={t(`Remove MCP ${srv.name}`, `Удалить MCP ${srv.name}`)}
                    onClick={() => backends.removeScopedMcpServer(srv.name)}
                  >
                    <Trash2 size={14} aria-hidden="true" />
                  </button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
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
