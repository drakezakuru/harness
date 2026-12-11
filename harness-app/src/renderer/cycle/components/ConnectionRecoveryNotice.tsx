import { useEffect, useRef, useState } from "react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import { CONNECTION_GRACE_MS, CONNECTION_STILL_MS, connectionPhase } from "../connection";

import "./connection-notice.css";

/**
 * S134-21: pure notice driven by props so the grace/reconnecting timeline can be
 * tested without a live host. `CycleConnectionNotice` wires it to the cycle store.
 */
export function ConnectionRecoveryNotice({
  unavailable,
  loading = false,
  detail = null,
  onRetry,
  graceMs = CONNECTION_GRACE_MS,
  stillMs = CONNECTION_STILL_MS,
}: {
  unavailable: boolean;
  loading?: boolean;
  detail?: string | null;
  onRetry: () => void;
  graceMs?: number;
  stillMs?: number;
}) {
  const { language } = useI18n();
  const [failedSince, setFailedSince] = useState<number | null>(() => (unavailable ? Date.now() : null));
  const [now, setNow] = useState(() => Date.now());
  const autoRetried = useRef(false);

  useEffect(() => {
    if (unavailable) setFailedSince((previous) => previous ?? Date.now());
    else {
      setFailedSince(null);
      autoRetried.current = false;
    }
  }, [unavailable]);

  useEffect(() => {
    if (failedSince === null) return;
    const timer = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(timer);
  }, [failedSince]);

  const phase = connectionPhase(unavailable, failedSince === null ? 0 : now - failedSince, graceMs, stillMs);

  // One automatic retry at the end of the grace period; a manual Retry is always available.
  useEffect(() => {
    if (phase !== "reconnecting" || autoRetried.current) return;
    autoRetried.current = true;
    onRetry();
  }, [phase, onRetry]);

  if (phase === "online" || phase === "grace") return null;

  const t = (en: string, ru: string) => (language === "ru" ? ru : en);
  const still = phase === "still_reconnecting";
  return (
    <div
      className="cy-connection-notice"
      role="status"
      aria-live="polite"
      data-testid="connection-recovery-notice"
      data-phase={phase}
    >
      <div className="cy-connection-copy">
        <strong>{still ? t("Still reconnecting", "Переподключение продолжается") : t("Reconnecting…", "Переподключение…")}</strong>
        <span>
          {still
            ? t(
                "The local engine has not answered yet. The cycle keeps running on this device; retry the connection or wait.",
                "Локальный движок пока не ответил. Цикл продолжает работать на этом устройстве; повторите подключение или подождите.",
              )
            : t(
                "Waiting for the local engine to answer. This usually takes a few seconds.",
                "Ждём ответа локального движка. Обычно это занимает несколько секунд.",
              )}
        </span>
        {detail && <small className="cy-connection-detail">{detail}</small>}
      </div>
      <button type="button" disabled={loading} onClick={onRetry}>
        {loading ? t("Retrying…", "Повтор…") : t("Retry connection", "Повторить подключение")}
      </button>
    </div>
  );
}

/** Connected form used by CyclePanel: real-engine status only. */
export default function CycleConnectionNotice() {
  const cycle = useCycle();
  if (cycle.engineMode !== "real") return null;
  return (
    <ConnectionRecoveryNotice
      unavailable={cycle.statusUnavailable}
      loading={cycle.statusLoading}
      detail={cycle.error}
      onRetry={cycle.retryStatus}
    />
  );
}
