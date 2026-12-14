import { createContext, useContext, useEffect, useRef, type ReactNode } from "react";

export interface EscapeLayer {
  id: string;
  close: () => void;
}

export type EscapeKeyEventLike = Pick<
  KeyboardEvent,
  "key" | "defaultPrevented" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey" | "target" | "preventDefault"
> & {
  isComposing?: boolean;
  keyCode?: number;
  repeat?: boolean;
};

function hasOwnEscapeHandler(target: EventTarget | null): boolean {
  if (!target) return false;
  if (typeof Element !== "undefined" && target instanceof Element) {
    return Boolean(target.closest("[data-escape-owner]"));
  }
  if (typeof Node !== "undefined" && target instanceof Node) {
    return Boolean(target.parentElement?.closest("[data-escape-owner]"));
  }
  return false;
}

/**
 * H08-S02-05: LIFO stack of dismissible UI layers (popovers, menus, drawers, panels).
 * Pressing Escape closes ONLY the topmost layer without resetting lower panels and
 * without hijacking dialogs/inputs that own Escape (`defaultPrevented` or `data-escape-owner`).
 */
export class EscapeLayerStack {
  private layers: EscapeLayer[] = [];

  get openLayers(): readonly EscapeLayer[] {
    return this.layers;
  }

  get size(): number {
    return this.layers.length;
  }

  has(id: string): boolean {
    return this.layers.some((layer) => layer.id === id);
  }

  peek(): EscapeLayer | undefined {
    return this.layers[this.layers.length - 1];
  }

  push(id: string, close: () => void): () => void {
    const existing = this.layers.findIndex((layer) => layer.id === id);
    if (existing !== -1) {
      this.layers.splice(existing, 1);
    }
    this.layers.push({ id, close });
    return () => this.remove(id);
  }

  update(id: string, close: () => void): void {
    const layer = this.layers.find((entry) => entry.id === id);
    if (layer) layer.close = close;
  }

  remove(id: string): void {
    const idx = this.layers.findIndex((layer) => layer.id === id);
    if (idx !== -1) this.layers.splice(idx, 1);
  }

  clear(): void {
    this.layers.length = 0;
  }

  handleEscape(event: EscapeKeyEventLike): boolean {
    if (event.defaultPrevented || event.repeat) return false;
    if (event.isComposing || event.keyCode === 229) return false;
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return false;
    if (event.key.toLowerCase() !== "escape") return false;
    if (hasOwnEscapeHandler(event.target)) return false;

    const top = this.layers.pop();
    if (!top) return false;

    event.preventDefault();
    top.close();
    return true;
  }
}

const EscapeLayerContext = createContext<EscapeLayerStack | null>(null);

export function EscapeLayerProvider({
  children,
  suspended = false,
  stack: externalStack,
}: {
  children: ReactNode;
  suspended?: boolean;
  stack?: EscapeLayerStack;
}) {
  const internalRef = useRef<EscapeLayerStack | null>(null);
  if (!internalRef.current) {
    internalRef.current = externalStack ?? new EscapeLayerStack();
  }
  const stack = externalStack ?? internalRef.current;
  const suspendedRef = useRef(suspended);
  suspendedRef.current = suspended;

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (suspendedRef.current) return;
      stack.handleEscape(event);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [stack]);

  return <EscapeLayerContext.Provider value={stack}>{children}</EscapeLayerContext.Provider>;
}

export function useEscapeLayerStack(): EscapeLayerStack | null {
  return useContext(EscapeLayerContext);
}

/**
 * Registers an active popover/menu/drawer on the EscapeLayerStack.
 * Re-renders update the close handler in place without disturbing LIFO z-order.
 */
export function useEscapeLayer(id: string, active: boolean, onClose: () => void): void {
  const stack = useContext(EscapeLayerContext);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    if (!stack || !active) return;
    return stack.push(id, () => closeRef.current());
  }, [stack, id, active]);
}
