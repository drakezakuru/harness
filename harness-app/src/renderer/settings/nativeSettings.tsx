import { useEffect, useState } from "react";
import type { CliFrame } from "../../shared/ipc";
import type { DesktopClient } from "../api/client";
import { useI18n } from "../i18n";

export interface NativeSettingsScope {
  client: DesktopClient;
  folderId: string | null;
}
type Section = "skills" | "hooks" | "mcp" | "subagents" | "data-memory" | "commands";
type Load<T> = { scope: NativeSettingsScope; section: Section; items?: T[]; frame?: CliFrame; error?: string };

export function displayError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

export function useSettingsItems<T>(scope: NativeSettingsScope | undefined, section: Section, defaults: T[]) {
  const client = scope?.client, folderId = scope?.folderId;
  const [loaded, setLoaded] = useState<Load<T> | null>(null);
  useEffect(() => {
    if (!client || !folderId) return;
    let alive = true;
    const info = { scope: { client, folderId }, section };
    const request = section === "commands"
      ? client.invokeFrame("commands.list", {}, folderId)
      : client.invokeFrame("workspace.settings", { settingsSection: section }, folderId);
    void request.then(frame => {
      const data = section === "commands" ? frame.commands : frame.section === section ? frame.items : null;
      if (!Array.isArray(data)) throw new Error("The desktop returned an invalid settings response.");
      if (alive) setLoaded({ ...info, items: data as T[], frame });
    }).catch(error => { if (alive) setLoaded({ ...info, error: displayError(error) }); });
    return () => { alive = false; };
  }, [client, folderId, section]);
  const current = loaded?.scope.client === client && loaded?.scope.folderId === folderId && loaded?.section === section ? loaded : null;
  return {
    items: scope ? current?.items ?? [] : defaults,
    frame: current?.frame,
    error: current?.error,
    loading: Boolean(scope?.folderId && !current),
    missingFolder: Boolean(scope && !scope.folderId),
  };
}

export function SettingsInventoryStatus({ loading, error, missingFolder, empty }: { loading: boolean; error?: string; missingFolder: boolean; empty: boolean }) {
  const { t } = useI18n();
  if (error) return <p className="ss-detail" role="alert">{error}</p>;
  if (loading) return <p className="ss-detail" role="status">{t("Loading workspace settings…", "Загрузка настроек проекта…")}</p>;
  if (missingFolder) return <p className="ss-detail">{t("Choose a workspace folder to see its settings.", "Выберите рабочую папку, чтобы увидеть её настройки.")}</p>;
  return empty ? <p className="ss-detail">{t("No entries in this workspace.", "В этом проекте нет записей.")}</p> : null;
}
