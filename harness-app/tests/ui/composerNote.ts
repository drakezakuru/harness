import { fireEvent, screen } from "@testing-library/react";

/**
 * W046-05: Enter starts a cycle; a plain chat note is the "Note" action in the Composer "+" menu.
 * Opens the "+" menu if it is not already open.
 */
export function saveNote(value?: string, box = screen.getByRole("textbox", { name: /^(Message|Сообщение)$/ })) {
  if (value !== undefined) fireEvent.change(box, { target: { value } });
  if (!screen.queryByRole("button", { name: /^(Note|Заметка)$/ })) {
    const plus = screen.queryByTestId("composer-plus") ?? screen.getByLabelText(/^(Local actions|Локальные действия|Files and context|Файлы и контекст)$/);
    fireEvent.click(plus);
  }
  fireEvent.click(screen.getByRole("button", { name: /^(Note|Заметка)$/ }));
}
