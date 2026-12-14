import { TriangleAlert } from "lucide-react";
import { useI18n } from "../i18n";
import { foreignClaims, type FileClaimInfo } from "./fileClaims";

/** Soft (advisory) warning badge: files in this tab are claimed by another active worker. */
export default function FileClaimBadge({ claims, tabId }: { claims?: readonly FileClaimInfo[]; tabId: string }) {
  const { t } = useI18n();
  const foreign = foreignClaims(claims, tabId);
  if (foreign.length === 0) return null;
  const detail = foreign.map(c => `${c.path} — ${c.workerId}`).join("\n");
  const text = t(`${foreign.length} file(s) claimed by another tab`, `Файлов занято другой вкладкой: ${foreign.length}`);
  return (
    <span className="hc-claim-badge" role="status" title={detail} aria-label={`${text}: ${detail}`}>
      <TriangleAlert size={12} aria-hidden="true" />{foreign.length}
    </span>
  );
}
