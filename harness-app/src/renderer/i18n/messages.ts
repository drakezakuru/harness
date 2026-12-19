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
  // ── Z5 (0.1.4.6): settings window mode and session presets. Keys `settings.*`, `presets.*` only. ──
  "settings.title": { en: "Settings", ru: "Настройки" },
  "settings.back": { en: "Back to work", ru: "Назад к работе" },
  "settings.search": { en: "Search settings", ru: "Поиск в настройках" },
  "settings.noMatches": { en: "Nothing found", ru: "Ничего не найдено" },
  "settings.backends": { en: "Backends and API keys", ru: "Бэкенды и ключи API" },
  "settings.roles.files": { en: "Role files in this folder", ru: "Файлы ролей в этой папке" },
  "settings.roles.file": { en: "Role file in this folder", ru: "Файл роли в этой папке" },
  "settings.roles.new": { en: "New role file", ru: "Новый файл роли" },
  "settings.roles.newTitle": { en: "Save a new read-only workspace role", ru: "Сохраните новую роль проекта только для чтения" },
  "settings.roles.newHint": { en: "Use a name that is not taken yet", ru: "Укажите имя, которого ещё нет" },
  "settings.sections": { en: "Settings sections", ru: "Разделы настроек" },
  "settings.group.basics": { en: "Basics", ru: "Основное" },
  "settings.group.agent": { en: "Agent", ru: "Агент" },
  "settings.group.data": { en: "Data", ru: "Данные" },
  "settings.page.general": { en: "General", ru: "Общие" },
  "settings.page.appearance": { en: "Appearance", ru: "Внешний вид" },
  "settings.page.model": { en: "Models", ru: "Модели" },
  "settings.page.keys": { en: "Keyboard", ru: "Клавиши" },
  "settings.page.access": { en: "Access and sandbox", ru: "Доступ и песочница" },
  "settings.page.memory": { en: "Memory", ru: "Память" },
  "settings.page.subagents": { en: "Subagents", ru: "Субагенты" },
  "settings.page.skills": { en: "Skills and plugins", ru: "Скиллы и плагины" },
  "settings.page.mcp": { en: "MCP servers", ru: "MCP-серверы" },
  "settings.page.hooks": { en: "Hooks and commands", ru: "Хуки и команды" },
  "settings.page.presets": { en: "Session presets", ru: "Пресеты сессий" },
  "settings.page.usage": { en: "Statistics", ru: "Статистика" },
  "settings.page.diagnostics": { en: "Nodes and diagnostics", ru: "Узлы и диагностика" },
  "presets.title": { en: "Session presets", ru: "Пресеты сессий" },
  "presets.sidebar": { en: "Presets", ru: "Пресеты" },
  "presets.apply": { en: "Apply", ru: "Применить" },
  "presets.applyTo": { en: "Start a new task with this context", ru: "Начать новую задачу с этим контекстом" },
  "presets.applied": { en: "Preset applied: a new session was created.", ru: "Пресет применён: создана новая сессия." },
  "presets.needFolder": { en: "Choose a project folder first.", ru: "Сначала выберите папку проекта." },
  "presets.untrusted": { en: "imported, needs trust", ru: "импортирован, нужно доверие" },
  "presets.layer.conversation": { en: "conversation", ru: "разговор" },
  "presets.layer.conversationTo": { en: "conversation up to turn {turn}", ru: "разговор до хода {turn}" },
  "presets.layer.summary": { en: "summary", ru: "резюме" },
  "presets.layer.instructionsShort": { en: "instructions", ru: "инструкции" },
  "presets.layer.settingsShort": { en: "settings", ru: "настройки" },
  "presets.layer.filesSnapshot": { en: "folder snapshot", ru: "снимок папки" },
  "presets.layer.desktopShort": { en: "view", ru: "вид" },
} as const satisfies Record<string, Readonly<Record<"en" | "ru", string>>>;

export type MessageKey = keyof typeof messages;
