import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { useStudio } from "../studio";

interface SetupStatus {
  configured: boolean;
  tested: boolean;
}
const Context = createContext<{ status: SetupStatus | null; update: (status: SetupStatus) => void } | null>(null);

/** The test verdict is intentionally per-window and refers only to the saved profile. */
export function ModelSetupProvider({ children }: { children: ReactNode }) {
  const { client, info } = useStudio();
  const supported = info?.operations.includes("model.get") === true;
  const [status, update] = useState<SetupStatus | null>(null);
  useEffect(() => {
    if (!client || !supported) return;
    let live = true;
    void client.invokeFrame("model.get").then(frame => {
      if (live && typeof frame.configured === "boolean") {
        const configured = frame.configured;
        update(previous => previous ?? { configured, tested: false });
      }
    }).catch(() => {}); // The Settings form provides explicit retry and actionable errors.
    return () => { live = false; };
  }, [client, supported]);
  return <Context.Provider value={{ status, update }}>{children}</Context.Provider>;
}

export function useModelSetup() { return useContext(Context); }