/**
 * Shared ru/en dictionary for the main screens (W045-13). Component-local copy keeps
 * using `t(en, ru)`; strings shared by several components or by tests live here.
 */
export const messages = {
  greetingHello: { en: "Hello", ru: "Здравствуйте" },
  greetingRealHint: {
    en: "Describe a task and press Send to review the cycle launch settings.",
    ru: "Опишите задачу и нажмите «Отправить», чтобы проверить параметры запуска цикла.",
  },
  greetingFakeHint: {
    en: "Describe a task and press Send to set up a cycle in a local simulation.",
    ru: "Опишите задачу и нажмите «Отправить», чтобы настроить цикл в локальной симуляции.",
  },
  greetingNoteHint: {
    en: "To save a note without starting an agent, choose + → Note.",
    ru: "Чтобы сохранить заметку без запуска агента, выберите + → «Заметка».",
  },
  composerNote: { en: "Note", ru: "Заметка" },
  composerNoteTitle: {
    en: "Save the text as a note in this thread. No agent is started.",
    ru: "Сохранить текст как заметку в этом треде. Агент не запускается.",
  },
  cycleHeading: { en: "Cycle", ru: "Цикл" },
} as const satisfies Record<string, Readonly<Record<"en" | "ru", string>>>;

export type MessageKey = keyof typeof messages;
