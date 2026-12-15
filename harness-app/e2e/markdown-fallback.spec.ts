import { expect, test } from "@playwright/test";
import { saveNote } from "./composer-note";

test("a missing Markdown chunk leaves the local thread and unsent draft usable", async ({ page, context, baseURL }) => {
  const origin = new URL(baseURL!).origin;
  const isMarkdown = (url: URL) => url.origin === origin && /^\/assets\/MarkdownView-[^/]+\.js$/.test(url.pathname);
  const problems: string[] = [], imports: string[] = [];
  let aborted = "", documents = 0;
  page.on("request", request => {
    if (isMarkdown(new URL(request.url()))) imports.push(request.url());
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) documents++;
  });
  page.on("pageerror", error => problems.push(`pageerror: ${error.message}`));
  page.on("console", msg => {
    if (msg.type() !== "error" && msg.type() !== "warning") return;
    const firstLine = msg.text().split("\n")[0];
    if (aborted && ((msg.location().url === aborted && firstLine === "Failed to load resource: net::ERR_FAILED") ||
        firstLine === `TypeError: Failed to fetch dynamically imported module: ${aborted}`)) {
      console.warn(`[simulated Markdown import failure] ${firstLine}`);
    } else problems.push(`console.${msg.type()}: ${msg.text()}`);
  });
  await context.route("**/*", route => {
    const req = route.request(), url = new URL(req.url());
    if (req.method() === "GET" && url.origin === origin && (url.pathname === "/" || url.pathname.startsWith("/assets/"))) return route.continue();
    problems.push(`Unexpected request: ${req.method()} ${url.origin}${url.pathname}`);
    return route.abort("blockedbyclient");
  });
  await context.routeWebSocket("**/*", socket => { problems.push("Unexpected WebSocket"); socket.close(); });

  await page.goto("/");
  const editor = page.getByRole("textbox", { name: /^(Message|Сообщение)$/ });
  await expect(editor).toBeVisible();
  expect(imports).toEqual([]);
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  await page.route(isMarkdown, async route => {
    await pending;
    aborted = route.request().url();
    await route.abort("failed");
  }, { times: 1 });

  const history = page.getByRole("log"), raw = history.locator(".hc-assistant .hc-plain");
  const authored = "Review this locally", draft = "  Не отправлено\n```js\n  const x = '<em>literal</em>';\n```  ";
  let original: string | null;
  try {
    await editor.fill(authored);
    await saveNote(page);
    await editor.fill(draft);
    await expect(raw).toContainText("**Diff**"); // The real Suspense placeholder, before the failure.
    original = await raw.textContent();
    expect(imports).toHaveLength(1);
  } finally { release(); }

  const notice = history.getByRole("status");
  await expect(notice).toHaveText(/formatting.*continue/i);
  expect(await raw.textContent()).toBe(original);
  await expect(editor).toHaveValue(draft);
  await expect(editor).toBeFocused();
  await expect(page.getByRole("heading", { level: 1, name: authored })).toBeVisible();

  await page.getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("tab", { name: "Appearance" }).click();
  await page.getByRole("combobox", { name: "Interface language" }).selectOption("ru");
  await page.getByRole("button", { name: "Закрыть настройки" }).click();
  await expect(notice).toHaveText(/форматирован.*продолжать/i);
  await expect(editor).toHaveValue(draft);
  await saveNote(page);
  await expect(history).toContainText(draft.trim());
  await expect(notice).toHaveCount(2); // A new reply also survives the cached rejection.
  expect(imports).toEqual([aborted]);
  expect(documents, "no reload").toBe(1);
  expect(problems).toEqual([]);
});
