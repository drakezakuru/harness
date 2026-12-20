import { useState } from "react";
import { useI18n } from "../i18n";
import { displayError, SettingsInventoryStatus, useSettingsItems, type NativeSettingsScope } from "./nativeSettings";

export interface SlashCommandItem {
  name: string;
  preview: string;
  maxPermission?: "read_only" | "ask" | "full";
}

const DEFAULT_COMMANDS: SlashCommandItem[] = [
  { name: "review-pr", preview: "Inspect recent diff against safety & test invariants for $ARGUMENTS", maxPermission: "read_only" },
  { name: "verify-tests", preview: "Run allowlisted checks for module $ARGUMENTS", maxPermission: "ask" },
];

export default function CommandsSection({ scope }: { scope?: NativeSettingsScope }) {
  const { t } = useI18n();
  const inventory = useSettingsItems(scope, "commands", DEFAULT_COMMANDS);
  const commands = inventory.items;
  const [argsText, setArgsText] = useState(scope ? "" : "auth");
  const [previewOut, setPreviewOut] = useState<string | null>(null);

  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  async function showPreview(cmd: SlashCommandItem) {
    setError(null); setPreviewOut(null);
    if (!scope) { setPreviewOut(cmd.preview.replace(/\$ARGUMENTS\b/g, () => argsText)); return; }
    if (!scope.folderId || busy) return;
    setBusy(true);
    try {
      const frame = await scope.client.invokeFrame("commands.preview", { commandName: cmd.name, ...(argsText ? { argsText } : {}) }, scope.folderId);
      if (typeof frame.preview !== "string") throw new Error("Invalid command preview.");
      setPreviewOut(frame.preview);
    } catch (err) { setError(displayError(err)); }
    finally { setBusy(false); }
  }

  return (
    <div className="sx-stack">
      <p className="sx-detail">
        {t(
          "Project slash-commands from .harness/commands/*.md: single-pass substitution rendered inside <untrusted_content> without inline shell execution.",
          "Проектные slash-команды из .harness/commands/*.md: однопроходная подстановка в <untrusted_content> без inline-shell.",
        )}
      </p>
      <label className="sx-s-row sx-card">
        <span>{t("Preview arguments", "Аргументы предпросмотра")}</span>
        <input
          type="text"
          className="sx-s-input"
          value={argsText}
          onChange={(e) => setArgsText(e.currentTarget.value)}
        />
      </label>
      <div className="sx-card sx-stack">
        {scope && <SettingsInventoryStatus {...inventory} empty={!commands.length} />}
        {commands.map((c) => (
          <div key={c.name} className="sx-s-row">
            <div>
              <strong>/{c.name}</strong>
              {c.maxPermission && <small> · max: {c.maxPermission}</small>}
            </div>
            <button
              type="button"
              className="sx-button"
              disabled={busy}
              onClick={() => void showPreview(c)}
            >
              {t("Preview", "Предпросмотр")}
            </button>
          </div>
        ))}
      </div>
      {error && <p role="alert">{error}</p>}
      {previewOut !== null && (
        <pre className="sx-card" role="status">
          {previewOut}
        </pre>
      )}
    </div>
  );
}
