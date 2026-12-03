import { expect, test } from "@playwright/test";

test("EN/RU language switch translates Cycle UI while preserving wire permission values", async ({ page }) => {
  await page.goto("/");

  await page.getByRole("button", { name: "Cycle", exact: true }).click();
  const startCard = page.getByRole("region", { name: "Cycle launch configuration" });
  const permSelect = startCard.getByLabel("Cycle permission mode");
  await permSelect.selectOption("read_only");
  await expect(permSelect).toHaveValue("read_only");

  // Open Settings -> Appearance -> switch to Russian
  await page.getByRole("textbox", { name: "Message" }).click();
  await page.keyboard.press("Control+,");
  const settings = page.getByRole("dialog", { name: "Settings" });
  await settings.getByRole("tab", { name: "Appearance" }).click();
  await settings.getByRole("combobox", { name: "Interface language" }).selectOption("ru");
  await page.getByRole("button", { name: "Закрыть настройки" }).click();

  await expect(page.getByText("Фейковое ядро")).toBeVisible();
  await expect(page.getByText("Сеть: запрещена")).toBeVisible();
  const ruStartCard = page.getByRole("region", { name: "Настройка запуска цикла" });
  await expect(ruStartCard.getByLabel("Режим разрешений цикла")).toHaveValue("read_only");
});
