import { fireEvent, screen } from "@testing-library/react";

/**
 * W045-12: Send with a task opens Start cycle; a plain chat note is the "Note" action
 * in the Composer "+" menu. Tests that need a local note thread use this helper.
 */
export function saveNote(value?: string, box = screen.getByRole("textbox", { name: /^(Message|Сообщение)$/ })) {
  if (value !== undefined) fireEvent.change(box, { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: /^(Note|Заметка)$/ }));
}
