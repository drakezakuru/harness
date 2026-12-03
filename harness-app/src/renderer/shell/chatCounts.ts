const ruForms = {
  character: ["символ", "символа", "символов"],
  message: ["сообщение", "сообщения", "сообщений"],
  file: ["файл", "файла", "файлов"],
} as const;
const rules = new Intl.PluralRules("ru");
const numbers = { en: new Intl.NumberFormat("en"), ru: new Intl.NumberFormat("ru") };

/** Counts are nonnegative integers; Russian groups 11–14 separately from 1–4. */
export function chatCount(language: "en" | "ru", n: number, unit: keyof typeof ruForms) {
  if (language === "en") return `${numbers.en.format(n)} ${unit}${n === 1 ? "" : "s"}`;
  const form = rules.select(n);
  return `${numbers.ru.format(n)} ${ruForms[unit][form === "one" ? 0 : form === "few" ? 1 : 2]}`;
}
