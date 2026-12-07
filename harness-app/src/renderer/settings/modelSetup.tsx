import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { useStudio } from "../studio";

const TESTED_STORAGE_KEY = "sqwidix:model_tested_profile";

interface SetupStatus {
  configured: boolean;
  tested: boolean;
  fingerprint?: string;
}

function profileFingerprint(frame: Record<string, unknown>): string {
  return JSON.stringify([
    typeof frame.baseUrl === "string" ? frame.baseUrl : "",
    typeof frame.model === "string" ? frame.model : "",
    typeof frame.fallbackBaseUrl === "string" ? frame.fallbackBaseUrl : "",
    typeof frame.fallbackModel === "string" ? frame.fallbackModel : "",
    typeof frame.fallbackKeyFile === "string" ? frame.fallbackKeyFile : "",
    typeof frame.waitWindowS === "number" && frame.waitWindowS > 0 ? String(frame.waitWindowS) : "",
  ]);
}

const Context = createContext<{ status: SetupStatus | null; update: (status: SetupStatus) => void } | null>(null);

/** The test verdict persists across restarts for the same unchanged saved profile. */
export function ModelSetupProvider({ children }: { children: ReactNode }) {
  const { client, info } = useStudio();
  const supported = info?.operations.includes("model.get") === true;
  const [status, setStatus] = useState<SetupStatus | null>(null);
  const lastFp = useRef<string>("");

  const update = useCallback((next: SetupStatus) => {
    setStatus(next);
    const fp = next.fingerprint ?? lastFp.current;
    if (fp) lastFp.current = fp;
    try {
      if (next.configured && next.tested && fp) {
        localStorage.setItem(TESTED_STORAGE_KEY, fp);
      } else {
        localStorage.removeItem(TESTED_STORAGE_KEY);
      }
    } catch {
      // Ignore storage errors in restricted environments.
    }
  }, []);

  useEffect(() => {
    if (!client || !supported) return;
    let live = true;
    void client.invokeFrame("model.get").then(frame => {
      if (live && typeof frame.configured === "boolean") {
        const configured = frame.configured;
        const fp = profileFingerprint(frame);
        lastFp.current = fp;
        let tested = false;
        if (configured) {
          try {
            tested = localStorage.getItem(TESTED_STORAGE_KEY) === fp;
          } catch {
            tested = false;
          }
        }
        setStatus(previous => previous ?? { configured, tested, fingerprint: fp });
      }
    }).catch(() => {}); // The Settings form provides explicit retry and actionable errors.
    return () => { live = false; };
  }, [client, supported]);
  return <Context.Provider value={{ status, update }}>{children}</Context.Provider>;
}

export function useModelSetup() { return useContext(Context); }
