import { useMemo, useState } from "react";
import type { DiffEntry, DiffOrigin } from "../studio/types";

// Offset in the original patch, never in a presentation's (possibly paired) rows.
export type DiffAnchor = { sourceIndex: number; side: "old" | "new"; number: number };
export const anchorKey = ({ sourceIndex, side, number }: DiffAnchor) => `${sourceIndex}:${side}:${number}`;

type FileDrafts = { revision: DiffEntry; active: DiffAnchor | null; texts: ReadonlyMap<string, string> };
type Book = { scope: string; viewEpoch: number; files: ReadonlyMap<string, FileDrafts> };
const sameRevision = (entry: DiffEntry | null | undefined, previous: DiffEntry) => !!entry && entry.path === previous.path
  && entry.previousPath === previous.previousPath && entry.identity === previous.identity && entry.status === previous.status && entry.unified_diff === previous.unified_diff;

/** Owned by one StudioProvider. Nothing is serialized or shared across windows. */
export function useStudioDiffDrafts(threadId: string | null, folderId: string | null, origin: DiffOrigin, stagingId: string, reviewEpoch: number, entries: readonly DiffEntry[]) {
  const scopeFor = (thread: string | null) => JSON.stringify([thread, folderId, origin, stagingId, reviewEpoch]);
  const scope = scopeFor(threadId);
  const unique = useMemo(() => {
    const byPath = new Map<string, DiffEntry | null>();
    for (const entry of entries) byPath.set(entry.path, byPath.has(entry.path) ? null : entry);
    return byPath;
  }, [entries]);
  const [saved, save] = useState<Book>(() => ({ scope, viewEpoch: 0, files: new Map() }));
  // Reconcile before painting, including while the viewer is unmounted. Restoring old
  // contents later must not resurrect an editor invalidated by an intervening revision.
  let book = saved;
  // Only a different review/navigation resets the file UI; accepting the first message does not.
  if (saved.scope !== scope) book = { scope, viewEpoch: saved.viewEpoch + 1, files: new Map() };
  else if (saved.files.size) {
    const stale = [...saved.files].filter(([path, file]) => !sameRevision(unique.get(path), file.revision));
    if (stale.length) {
      const files = new Map(saved.files);
      for (const [path] of stale) files.delete(path);
      book = { ...saved, files };
    }
  }
  if (book !== saved) save(book);

  function update(entry: DiffEntry, change: (file: FileDrafts) => FileDrafts, nextScope = scope) {
    if (!sameRevision(unique.get(entry.path), entry)) return;
    save(prev => {
      // A first inline submit can already have moved this book to its accepted thread.
      if (prev.scope !== scope && prev.scope !== nextScope) return prev;
      const file = prev.files.get(entry.path) ?? { revision: entry, active: null, texts: new Map<string, string>() };
      const next = change(file);
      if (file === next && scope === nextScope) return prev;
      const files = new Map(prev.files);
      if (!next.active && !next.texts.size) files.delete(entry.path); else files.set(entry.path, next);
      return { ...prev, scope: nextScope, files };
    });
  }
  return {
    viewEpoch: book.viewEpoch,
    files: book.files,
    attachToNewThread(id: string) {
      // Called only by a successful submit from the empty conversation, never by navigation.
      if (threadId === null) save(prev => prev.scope === scope ? { ...prev, scope: scopeFor(id) } : prev);
    },
    canComment: (entry: DiffEntry) => unique.get(entry.path) === entry,
    open(entry: DiffEntry, at: DiffAnchor) {
      update(entry, file => file.active && anchorKey(file.active) === anchorKey(at) ? file : { ...file, active: at });
    },
    edit(entry: DiffEntry, at: DiffAnchor, value: string) {
      update(entry, file => {
        const texts = new Map(file.texts), key = anchorKey(at);
        if (value) texts.set(key, value); else texts.delete(key);
        return { ...file, texts };
      });
    },
    discard(entry: DiffEntry, at: DiffAnchor, acceptedThread?: string) {
      update(entry, file => {
        const key = anchorKey(at), texts = new Map(file.texts);
        texts.delete(key);
        return { ...file, texts, active: file.active && anchorKey(file.active) === key ? null : file.active };
      }, threadId === null && acceptedThread ? scopeFor(acceptedThread) : scope);
    },
  };
}
export type StudioDiffDrafts = ReturnType<typeof useStudioDiffDrafts>;
