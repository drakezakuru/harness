import { copy, textFor, type Language } from "../i18n";
import type { StudioMessage, StudioThread } from "./types";

const roles = {
  user: copy("You", "Вы"), assistant: copy("Assistant", "Ассистент"), tool: copy("Activity", "Действие"),
  thought: copy("Explanatory step", "Описание шага"), card: copy("Card", "Карточка"),
} satisfies Record<StudioMessage["role"], ReturnType<typeof copy>>;

export function transcriptText(thread: Pick<StudioThread, "title" | "messages">, language: Language): string {
  const heading = language === "en" ? "Transcript" : "Переписка";
  const entries = thread.messages.map(({ role, agent, text, card }) => {
    const speaker = textFor(roles[role], language) + (agent ? ` (${agent})` : "");
    const body = role === "card" && card ? `${card.title}\n${text}` : text;
    return `${speaker}:\n${body}`;
  });
  return [`${heading}: ${thread.title}`, ...entries].join("\n\n") + "\n";
}

export function transcriptFilename(title: string): string {
  // A fixed prefix also keeps Windows device names safe. Bound the UTF-8 length without splitting a code point.
  const words = title.normalize("NFC").replace(/[^\p{L}\p{M}\p{N}]+/gu, "-").replace(/^-/, "");
  const slug = Array.from(words).slice(0, 48).join("").replace(/-$/, "");
  return slug ? `transcript-${slug}.txt` : "transcript.txt";
}

export function downloadTranscript(text: string, title: string): boolean {
  const link = document.createElement("a");
  if (!("download" in link)) return false;
  let url: string | undefined;
  try {
    link.download = transcriptFilename(title);
    url = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
    link.href = url;
    document.body.append(link);
    link.click(); // Stay inside the user gesture. The browser owns the file and any save prompt.
    return true;
  } catch { return false; }
  finally {
    link.remove();
    if (url !== undefined) { const used = url; window.setTimeout(() => URL.revokeObjectURL(used), 1000); }
  }
}
