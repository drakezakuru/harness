export type WorkProfileId = "flash" | "cardinal" | "persistent" | "crash_test";

export interface WorkProfileOption {
  id: WorkProfileId;
  labelEn: string;
  labelRu: string;
  hintEn: string;
  hintRu: string;
}

export const WORK_PROFILE_OPTIONS: readonly WorkProfileOption[] = [
  {
    id: "flash",
    labelEn: "Flash",
    labelRu: "Flash",
    hintEn: "Minimal steps, focused edit",
    hintRu: "Минимум шагов, точечная правка",
  },
  {
    id: "cardinal",
    labelEn: "Cardinal",
    labelRu: "Cardinal",
    hintEn: "Root-cause investigation first",
    hintRu: "Поиск корневой причины",
  },
  {
    id: "persistent",
    labelEn: "Persistent",
    labelRu: "Persistent",
    hintEn: "Long run + background Reviewer",
    hintRu: "Долгая работа + фоновый Reviewer",
  },
  {
    id: "crash_test",
    labelEn: "Crash Test",
    labelRu: "Crash Test",
    hintEn: "Adversarial edge-case checks",
    hintRu: "Проверка граничных сценариев",
  },
];

export type SendShortcutMode = "enter" | "mod_enter";

export function shouldSendOnKeyDown(
  event: { key: string; shiftKey: boolean; metaKey: boolean; ctrlKey: boolean; isComposing?: boolean },
  mode: SendShortcutMode,
): boolean {
  if (event.key !== "Enter" || event.isComposing) return false;
  if (mode === "mod_enter") return event.metaKey || event.ctrlKey;
  return !event.shiftKey && !event.metaKey && !event.ctrlKey;
}
