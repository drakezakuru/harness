import { useEffect } from "react";

/** Ask the browser to warn about unsent text, not about merely visiting a thread.
 * Browsers control the wording and may require a prior user interaction. */
export function useBeforeLeave(hasUnsentText: boolean) {
  useEffect(() => {
    if (!hasUnsentText) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [hasUnsentText]);
}
