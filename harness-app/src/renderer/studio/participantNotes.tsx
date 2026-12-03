import {createContext, useContext, useState, type ReactNode} from "react";
import {useBeforeLeave} from "./useBeforeLeave";

function useNoteBook() {
  const [notes, setNotes] = useState<ReadonlyMap<string,string>>(() => new Map());
  useBeforeLeave([...notes.values()].some(note => note.trim().length > 0));
  return {notes, set(key: string, value: string) {
    setNotes(old => {
      const next = new Map(old);
      if (value) next.set(key,value); else next.delete(key);
      return next;
    });
  }};
}
const NoteBook = createContext<ReturnType<typeof useNoteBook> | null>(null);

export function ParticipantNotesProvider({children}: {children: ReactNode}) {
  const book = useNoteBook();
  return <NoteBook.Provider value={book}>{children}</NoteBook.Provider>;
}

export function useParticipantNote(threadId: string | undefined, name: string) {
  const book = useContext(NoteBook);
  if (!book) throw new Error("ParticipantNotesProvider missing");
  const key = JSON.stringify([threadId,name]);
  return [book.notes.get(key) ?? "", (value: string) => { if (threadId) book.set(key,value); }] as const;
}
