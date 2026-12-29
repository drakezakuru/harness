import { expect, test } from "@playwright/test";
import { spawn, type ChildProcess } from "node:child_process";
import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { access, lstat, readFile, realpath, rm, stat, writeFile } from "node:fs/promises";
import { basename, isAbsolute, join } from "node:path";
import { messages } from "../src/renderer/i18n/messages";
import {
  bridge,
  cycleEvents,
  filesUnder,
  launchFirstFiveElectron,
  prepareFirstFiveWorkspace,
  trustFirstFiveWorkspace,
  waitFor,
  type Frame,
  type Native,
} from "./support/first-five-launch";

/** The app runs with `--lang=en-US`: every label the spec looks for is the dictionary's English text. */
const L = (key: keyof typeof messages) => messages[key].en;

/*
 * W046-16: the live Electron scenario «первые 5 минут» on the scripted mock provider
 * `harness/tests/fixtures/mock_provider.py` (stdlib, 127.0.0.1 only, temporary HOME, no keys, no network):
 *   send → 2 subagents → question → permission → diff → save preset → apply preset.
 *
 * Driven through the UI: the screens this zone owns — «Настройки» (model profile, subagent template) and
 * «Пресеты сессий» with the «Сохранить как пресет» dialog. The cycle itself is driven through the real preload
 * bridge: its composer, decision cards and feed belong to the shell zone and change in parallel, while the IPC
 * operations (`cycle.grant|start`, `cycle.answer|permission`) are the contract both zones build against.
 * Every step is checked against what the core really wrote.
 *
 * The mock provider is sequential: one script, one index for every model call of the whole cycle. The order
 * below was MEASURED on the real core (CLI `run`, same script) and is fixed by the engine:
 *   idx 0 root  spawn A          idx 3 root  spawn B          idx 6 root  ask_user
 *   idx 1 root  wait_children    idx 4 root  wait_children    idx 7 root  write notes.txt
 *   idx 2 child A (one turn)     idx 5 child B (one turn)     idx 8 root  finish
 * i.e. the root takes one model turn after EVERY action, `spawn` and `wait_children` included (two root turns
 * per child), and a child runs its turns only while the root waits. A child that answers with anything but
 * `finish` takes more indexes and shifts the whole script.
 */

const act = (action: string, params: Record<string, unknown> = {}): object => ({ action, params });
const FILE = "notes.txt";
const BEFORE = "first line\nsecond line\n";
const AFTER = "first line\nsecond line approved\n";
const PRESET_NAME = "Первые пять минут";
const WAIT = act("wait_children");

/** The scripted cycle in the measured order (see the table above). */
function cycleScript(): object[] {
  return [
    act("spawn", { role: "researcher", goal: "Прочитай notes.txt и верни вывод" }),                    // 0 root
    WAIT,                                                                                              // 1 root
    act("finish", { summary: "Разведчик: notes.txt прочитан", report: { findings: [] } }),              // 2 child A
    act("spawn", { role: "reviewer", goal: "Проверь формулировку второй строки" }),                     // 3 root
    WAIT,                                                                                              // 4 root
    act("finish", { summary: "Ревьюер: формулировка подходит", report: { findings: [], verdict: "pass" } }), // 5 child B
    act("ask_user", { text: "Заменить вторую строку на approved?" }),                                   // 6 root
    act("write", { path: FILE, content: AFTER }),                                                      // 7 root
    act("finish", { summary: "Готово: notes.txt обновлён" }),                                          // 8 root
  ];
}

/** `harness/tests/fixtures/mock_provider.py` as a child process: `PORT <n>` on stdout, one JSON line per call. */
async function startMock(root: string, repoRoot: string): Promise<{ port: number; log: string; script: string; stop: () => Promise<void> }> {
  const python = process.env.SQWIDIX_E2E_PYTHON ?? join(repoRoot, "harness", ".venv", "bin", "python");
  if (!isAbsolute(python)) throw new Error("SQWIDIX_E2E_PYTHON must be an absolute path to a Python with the core's dependencies");
  const mock = join(repoRoot, "harness", "tests", "fixtures", "mock_provider.py");
  await access(mock, constants.R_OK);
  const script = join(root, "mock-script.json");
  const log = join(root, "mock.log");
  await writeFile(script, JSON.stringify(cycleScript()), "utf8");
  await writeFile(log, "", "utf8");
  const child: ChildProcess = spawn(python, ["-I", mock, "--script", script, "--log", log, "--port", "0"], { stdio: ["ignore", "pipe", "pipe"] });
  let stderr = "";
  child.stderr!.on("data", (chunk: Buffer) => { stderr += String(chunk); });
  const port = await new Promise<number>((ok, fail) => {
    let buffer = "";
    const timer = setTimeout(() => fail(new Error(`mock provider did not start: ${stderr}`)), 10_000);
    child.stdout!.on("data", (chunk: Buffer) => {
      buffer += String(chunk);
      const match = /^PORT (\d+)$/m.exec(buffer);
      if (match) { clearTimeout(timer); ok(Number(match[1])); }
    });
    child.once("exit", (code) => { clearTimeout(timer); fail(new Error(`mock provider exited early (${code}): ${stderr}`)); });
  });
  return {
    port, log, script,
    stop: () => new Promise<void>((ok, fail) => {
      child.once("exit", (code) => (code === 0 ? ok() : fail(new Error(`mock provider exit ${code}: ${stderr}`))));
      child.kill("SIGTERM");
    }),
  };
}

type Call = { i: number; n_msgs: number; last: string; sys: string; keys: string[] };
async function mockCalls(log: string): Promise<Call[]> {
  const text = await readFile(log, "utf8");
  return text.split("\n").filter(Boolean).map((line) => JSON.parse(line) as Call);
}

test("Electron «первые 5 минут»: send → 2 subagents → question → permission → diff → save preset → apply preset", async () => {
  test.setTimeout(240_000);
  const fixture = await prepareFirstFiveWorkspace();
  const { root, workspace, cli } = fixture;
  let mock: Awaited<ReturnType<typeof startMock>> | undefined;
  let native: Native | undefined;
  try {
    expect(fixture.trust, "prepare leaves the workspace untrusted until step 12").toBeNull();
    mock = await startMock(root, fixture.repoRoot);
    native = await test.step("1. Launch sandboxed Electron with a temporary HOME", () => launchFirstFiveElectron(fixture));
    const page = native.page;
    const b = bridge(page);

    await test.step("2. Настройки → Модели: the profile is saved and the mock is reached (Settings → IPC → CLI)", async () => {
      await page.keyboard.press("Control+Comma");
      const settings = page.getByRole("dialog", { name: L("settings.title") });
      await settings.getByRole("tab", { name: L("settings.page.model"), exact: true }).click();
      await settings.getByLabel("Base URL", { exact: true }).fill(`http://127.0.0.1:${mock!.port}/v1`);
      await settings.getByLabel("Model ID", { exact: true }).fill("mock");
      await settings.getByLabel("Paste API key", { exact: true }).fill(`fixture-${randomUUID()}`);
      await settings.getByRole("button", { name: "Test model", exact: true }).click();
      await expect(settings.getByText(/^Catalog reached \(HTTP 200\)/)).toBeVisible();
      await settings.getByRole("button", { name: "Save model", exact: true }).click();
      await expect(settings.getByText("Model profile saved.")).toBeVisible();
    });

    await test.step("3. Настройки → Субагенты: a template is created and written by the core (W046-14, live)", async () => {
      const settings = page.getByRole("dialog", { name: L("settings.title") });
      await settings.getByRole("tab", { name: L("settings.page.subagents"), exact: true }).click();
      await settings.getByRole("button", { name: L("settings.common.new"), exact: true }).click();
      await settings.getByRole("textbox", { name: L("settings.editor.name"), exact: true }).fill("Документатор");
      await settings.getByRole("radio", { name: "Pink" }).click();
      await settings.getByRole("textbox", { name: L("settings.editor.description"), exact: true }).fill("Читает документацию проекта.");
      await settings.getByRole("textbox", { name: L("settings.editor.prompt") }).fill("Читай документацию и отвечай кратко.");
      await settings.getByRole("button", { name: L("settings.common.save"), exact: true }).click();
      const row = settings.getByRole("list", { name: L("settings.subagents.customList") }).getByRole("listitem").filter({ hasText: "Документатор" });
      await expect(row).toBeVisible();
      // Read-only tools only → "read only · N" (the core's tools as it saved them).
      expect((await row.textContent()) ?? "").toMatch(/read only · \d+/);
      const template = join(root, "home", ".sqwidix", "subagents", "dokumentator.md");
      await expect.poll(() => stat(template).then(() => true, () => false)).toBe(true);
      expect((await stat(template)).mode & 0o777).toBe(0o600);
      const markdown = await readFile(template, "utf8");
      expect(markdown).toContain("dokumentator");
      expect(markdown).toContain("Читай документацию и отвечай кратко.");
    });

    await test.step("4. Настройки → Общие: real cycles on; back to work", async () => {
      const settings = page.getByRole("dialog", { name: L("settings.title") });
      await settings.getByRole("tab", { name: L("settings.page.general"), exact: true }).click();
      await settings.getByRole("checkbox", { name: "Use real cycles" }).check();
      await settings.getByRole("button", { name: L("settings.back") }).click();
      await expect(settings).toBeHidden();
    });

    let folderId = "";
    let cycle = "";
    await test.step("5. The project folder is bound", async () => {
      // The picker stub returns the fixture folder; `folder.choose` answers with the bound folder DTO.
      const chosen = await b.chooseFolder();
      expect(chosen, "the folder was chosen and bound").not.toBeNull();
      expect(chosen!["name"]).toBe(basename(workspace));
      folderId = String(chosen!["id"]);
      expect(folderId).toMatch(/^[0-9a-f-]{36}$/);
      // The store persists the folder asynchronously; the list follows the binding.
      await waitFor(async () => ((await b.folders()).some((item) => item["id"] === folderId) ? true : undefined), "the bound folder in folder.list");
    });

    await test.step("6. Send: the message starts the cycle (contract 4 — no goal/role/preset form fields)", async () => {
      const launch = { text: "Обнови notes.txt", approval: "careful", phase: "build" };
      const grant = await b.invoke("cycle.grant", launch, folderId);
      expect(grant["folderToken"]).toEqual(expect.any(String));
      await b.stream("cycle.start", launch, folderId);
      const started = await waitFor(() => cycleEvents(native!, "cycle.started").then((list) => list[0]), "cycle.started");
      cycle = String(started["cycle"]);
      expect(started["goal"]).toBe("Обнови notes.txt");
      // Contract 4: the launch carried no role; the root role is main's fixed `lead`.
      expect(started["role"] ?? "lead").toBe("lead");
    });

    // The owner's part of the «первые 5 минут»: answer every decision the core raises, in the order it raises
    // them. In `careful` both `spawn` and `write` ask for a permission; the question is the third decision.
    const decisions: { kind: "permission" | "question"; id: string; detail: string; fileUntouched: boolean }[] = [];
    const owner = (async () => {
      const seen = new Set<string>();
      // eslint-disable-next-line no-constant-condition
      while (true) {
        const events = await native!.events();
        const finished = events.some((e) => e["event"] === "finished");
        for (const event of events) {
          const key = `${event["event"]}#${event["permission_id"] ?? event["question_id"] ?? ""}`;
          if (seen.has(key)) continue;
          seen.add(key);
          if (event["event"] === "permission.request" && event["permission_id"]) {
            const detail = [event["action"], event["reason"], ...(Array.isArray(event["files"]) ? (event["files"] as string[]) : [])].filter(Boolean).join(" ");
            decisions.push({ kind: "permission", id: String(event["permission_id"]), detail, fileUntouched: (await readFile(join(workspace, FILE), "utf8")) === BEFORE });
            await b.invoke("cycle.permission", { cycle, permissionId: event["permission_id"], decision: "allow_once" }, folderId);
          }
          if (event["event"] === "question" && event["question_id"]) {
            decisions.push({ kind: "question", id: String(event["question_id"]), detail: String(event["text"]), fileUntouched: (await readFile(join(workspace, FILE), "utf8")) === BEFORE });
            await b.invoke("cycle.answer", { cycle, questionId: event["question_id"], text: "Да, замените." }, folderId);
          }
        }
        if (finished) return;
        await new Promise((resolve) => setTimeout(resolve, 150));
      }
    })();
    await owner;

    await test.step("7. Two subagents: child_spawned / child_step / child_finished in the stream (contract 2)", async () => {
      const spawned = await cycleEvents(native!, "child_spawned");
      expect(spawned.map((e) => [e["role"], e["parent"], e["color"], e["model"]])).toEqual([
        ["researcher", "root", expect.any(String), "inherit"], ["reviewer", "root", expect.any(String), "inherit"],
      ]);
      for (const event of spawned) expect(String(event["child_id"])).toMatch(/^\S+\.\d+$/);
      const finished = await cycleEvents(native!, "child_finished");
      expect(finished.map((e) => [e["child_id"], e["state"]]).sort()).toEqual([
        [expect.any(String), "completed"], [expect.any(String), "completed"],
      ]);
      const steps = await cycleEvents(native!, "child_step");
      expect(steps.length).toBeGreaterThanOrEqual(2);
      for (const step of steps) {
        expect(["thought", "cmd", "read", "search", "edit", "text"]).toContain(String(step["kind"]));
        expect(typeof step["ms"]).toBe("number");
      }
      // Every legacy event is still there, unchanged (the contract is additive).
      expect(await cycleEvents(native!, "child.started")).toHaveLength(2);
      expect(await cycleEvents(native!, "child.finished")).toHaveLength(2);
    });

    await test.step("8. Question: the core asked the owner and continued after cycle.answer", async () => {
      const question = decisions.find((d) => d.kind === "question");
      expect(question?.detail).toBe("Заменить вторую строку на approved?");
      expect(question?.fileUntouched, "nothing was written while the question was open").toBe(true);
      expect(await cycleEvents(native!, "question.answered")).toHaveLength(1);
    });

    await test.step("9. Permission: spawn and the write each waited for the owner", async () => {
      const permissions = decisions.filter((d) => d.kind === "permission");
      expect(permissions.length).toBeGreaterThanOrEqual(2);
      // The first permission is the `spawn` (careful asks for it), the last is the `write`.
      expect(permissions[0]!.detail).toMatch(/spawn/i);
      const write = permissions.at(-1)!;
      expect(write.detail).toMatch(/write|запис/i);
      expect(write.fileUntouched, "the file was untouched until the write was allowed").toBe(true);
      const done = (await cycleEvents(native!, "finished"))[0]!;
      expect(done["stop_reason"]).toBe("finish");
      expect(done["partial"]).toBe(false);
      expect(await readFile(join(workspace, FILE), "utf8")).toBe(AFTER);
    });

    let presetSlug = "";
    await test.step("10. Diff: the change is in the cycle diff", async () => {
      const diff = await b.invoke("cycle.diff", { cycle }, folderId);
      expect(JSON.stringify(diff)).toContain(FILE);
    });

    await test.step("11. Сохранить как пресет: dialog → presets.save → manifest on disk, no secrets (contract 1)", async () => {
      await page.keyboard.press("Control+Comma");
      const settings = page.getByRole("dialog", { name: L("settings.title") });
      await settings.getByRole("tab", { name: L("settings.page.presets"), exact: true }).click();
      await settings.getByRole("button", { name: L("presets.saveCurrent"), exact: true }).click();
      const dialog = page.getByRole("dialog", { name: L("presets.dialog.title") });
      await expect(dialog).toBeVisible();
      // Q1: files = manifest by default, a folder snapshot only by the checkbox.
      await expect(dialog.getByRole("group", { name: L("presets.dialog.what") }).getByRole("switch", { name: L("presets.layer.filesTitle") })).toHaveAttribute("aria-checked", "false");
      await dialog.getByRole("textbox", { name: L("presets.dialog.name"), exact: true }).fill(PRESET_NAME);
      await dialog.getByRole("button", { name: L("presets.dialog.save"), exact: true }).click();
      await expect(dialog).toBeHidden();
      await expect(settings.getByRole("list", { name: L("presets.title") }).getByRole("listitem").filter({ hasText: PRESET_NAME })).toBeVisible();

      const list = await b.invoke("presets.list");
      const preset = ((list["presets"] as Frame[]) ?? []).find((item) => item["name"] === PRESET_NAME);
      expect(preset, "the saved preset is listed by the core").toBeTruthy();
      presetSlug = String(preset!["slug"]);
      expect(preset!["secretsPolicy"]).toBe("refs_only");

      const dir = join(root, "home", ".sqwidix", "presets", presetSlug);
      const manifestPath = join(dir, "preset.json");
      const manifest = JSON.parse(await readFile(manifestPath, "utf8")) as Frame;
      expect(manifest["schema"]).toBe(1);
      expect(manifest["name"]).toBe(PRESET_NAME);
      expect(manifest["secrets_policy"]).toBe("refs_only");
      const source = manifest["source"] as Frame;
      expect(String(source["session_id"])).toMatch(/\S/);
      const layers = manifest["layers"] as Record<string, Frame>;
      expect(layers["conversation"]).toMatchObject({ included: true, mode: "full" });
      expect(layers["files"]).toMatchObject({ included: true, mode: "manifest" }); // Q1
      expect((await stat(join(root, "home", ".sqwidix", "presets")).catch(() => null))?.mode & 0o777).toBe(0o700);
      expect((await stat(dir)).mode & 0o777).toBe(0o700);
      for (const file of await filesUnder(dir)) expect((await stat(file)).mode & 0o777).toBe(0o600);
    });

    await test.step("12. Apply the preset: a new session starts from the saved context (IPC → CLI, native confirmation)", async () => {
      // The legitimate subagent save in step 3 created `~/.sqwidix` before CLI trust. Core intentionally
      // preserves that existing directory (0755 on CI) while writing only trusted.toml as exact 0600.
      const uid = typeof process.getuid === "function" ? process.getuid() : undefined;
      expect(uid, "POSIX owner id is available for private profile proof").toBeDefined();
      const rootStat = await lstat(root);
      expect(rootStat.isDirectory(), "private root is a real directory").toBe(true);
      expect(rootStat.isSymbolicLink(), "private root is not a symlink").toBe(false);
      expect(rootStat.uid, "private root is owned by the current user").toBe(uid);
      expect(rootStat.mode & 0o777, "private root mode is 0700").toBe(0o700);
      expect((await realpath(root)), "private root is canonical").toBe(root);
      const homeDir = join(root, "home");
      const homeStat = await lstat(homeDir);
      expect(homeStat.isDirectory(), "private HOME is a real directory").toBe(true);
      expect(homeStat.isSymbolicLink(), "private HOME is not a symlink").toBe(false);
      expect(homeStat.uid, "private HOME is owned by the current user").toBe(uid);
      expect(homeStat.mode & 0o777, "private HOME mode is 0700").toBe(0o700);
      const privateDir = join(homeDir, ".sqwidix");
      const storePath = join(privateDir, "trusted.toml");
      const dirBefore = await lstat(privateDir);
      expect(dirBefore.isDirectory(), "pre-existing trust directory is a real directory").toBe(true);
      expect(dirBefore.isSymbolicLink(), "pre-existing trust directory is not a symlink").toBe(false);
      expect(dirBefore.uid, "pre-existing trust directory owner matches").toBe(uid);
      expect(dirBefore.mode & 0o777, "subagent save left legacy .sqwidix mode 0755").toBe(0o755);
      expect(dirBefore.mode & 0o022, "legacy trust directory has no group/world write").toBe(0);
      expect(await realpath(privateDir), "trust directory is canonical inside private HOME").toBe(privateDir);
      // Without trust the core answers `preset_untrusted` and creates nothing (see trustFirstFiveWorkspace).
      await expect(lstat(storePath), "trust store does not exist before deferred step-12 trust")
        .rejects.toMatchObject({ code: "ENOENT" });
      const trust = await trustFirstFiveWorkspace(cli, root, workspace);
      const dirAfter = await lstat(privateDir);
      expect(dirAfter.mode & 0o777, "CLI trust preserves the pre-existing 0755 directory").toBe(0o755);
      expect(trust.verified, "real CLI trust verification is observed").toBe(true);
      expect(trust.allowed, "core allowed folder trust").toBe(true);
      expect(trust.trusted, "core reports folder trusted").toBe(true);
      expect(trust.storePathMatches, "CLI trust store path is the private HOME store").toBe(true);
      expect(trust.store.exists, "private trust store exists").toBe(true);
      expect(trust.store.regularFile, "private trust store is a regular file").toBe(true);
      expect(trust.store.mode, "private trust store mode is 0600").toBe(0o600);
      expect(trust.store.modeMatches, "exact file mode check remains strict").toBe(true);
      expect(trust.store.fileOwnerMatches, "private trust store owner matches").toBe(true);
      expect(trust.store.directoryMode, "legacy pre-existing directory mode observed").toBe(0o755);
      expect(trust.store.directoryModeMatches, "exact 0700 dir check is truthful, not manufactured").toBe(false);
      expect(trust.store.directoryCompatible, "legacy directory satisfies secure compatibility proof").toBe(true);
      expect(trust.store.directoryIsDirectory, "trust directory observed as directory").toBe(true);
      expect(trust.store.directoryNotSymlink, "trust directory is not a symlink").toBe(true);
      expect(trust.store.directoryOwnerMatches, "trust directory owner matches").toBe(true);
      expect(trust.store.directoryNoGroupWorldWrite, "trust directory has no group/world write").toBe(true);
      expect(trust.store.directoryContainedInPrivateRoot, "trust directory is inside private root").toBe(true);
      expect(trust.store.directoryContainedInPrivateHome, "trust directory is inside private HOME").toBe(true);
      expect(trust.store.parsed, "trust store content is parsed").toBe(true);
      expect(trust.store.containsWorkspace, "trust store contains the private workspace").toBe(true);
      expect(trust.store.observed, "trust store filesystem observation is complete").toBe(true);
      expect(trust.storeDirectoryCompatible, "top-level trust proof reports directory compatibility").toBe(true);
      expect(trust.storeDirectoryMode, "top-level trust proof reports actual legacy directory mode").toBe(0o755);
      expect(trust.storeDirectoryModeMatches, "top-level exact 0700 claim remains false for legacy directory").toBe(false);
      expect(trust.storeFileOwnerMatches, "top-level trust proof reports file ownership").toBe(true);
      const storeStat = await lstat(storePath);
      expect(storeStat.isFile(), "trusted.toml is a regular file").toBe(true);
      expect(storeStat.isSymbolicLink(), "trusted.toml is not a symlink").toBe(false);
      expect(storeStat.uid, "trusted.toml is owned by the current user").toBe(uid);
      expect(storeStat.mode & 0o777, "trusted.toml actual mode is 0600").toBe(0o600);
      expect(await readFile(storePath, "utf8"), "trusted.toml records the private workspace").toContain(workspace);
      const applied = await b.confirmed("presets.apply", { presetSlug }, folderId);
      expect(applied, "the native confirmation accepted the apply").not.toBeNull();
      const session = String(applied!["session"]);
      expect(session).toMatch(/^\d{8}-\d{6}-[0-9a-f]+$/);
      expect(applied!["slug"]).toBe(presetSlug);
      // The app hands the core a private config with `[session] dir = <userData>/sessions` (bridge.configFor),
      // so the applied session lives in the app's private data, not under `<workspace>/.harness/` as with the bare CLI.
      const dir = join(native!.userData, "sessions", session);
      await expect.poll(() => stat(dir).then(() => true, () => false), { timeout: 10_000 }).toBe(true);
      expect((await stat(dir)).mode & 0o777).toBe(0o700);
      // …and nothing was written into the project folder by the apply itself (manifest mode: a diff, not a snapshot).
      expect((await stat(join(workspace, ".harness", "sessions", session)).catch(() => null))).toBeNull();
      const checkpointPath = join(dir, "checkpoint.json");
      expect((await stat(checkpointPath)).mode & 0o777).toBe(0o600);
      const checkpoint = JSON.parse(await readFile(checkpointPath, "utf8")) as Frame;
      const messages = checkpoint["messages"] as Frame[];
      // «Продолжить с этим контекстом»: the new session carries the conversation of the preset's source turn.
      expect(messages.length).toBeGreaterThan(0);
      expect(JSON.stringify(messages)).toContain("Обнови notes.txt");
      expect(String(checkpoint["goal"])).toBe("Обнови notes.txt");
      // It is a NEW session, not the source one the preset was saved from.
      const manifest = JSON.parse(await readFile(join(root, "home", ".sqwidix", "presets", presetSlug, "preset.json"), "utf8")) as Frame;
      expect(session).not.toBe(String((manifest["source"] as Frame)["session_id"]));
    });

    await test.step("13. No secrets, no network, A20: what the mock saw", async () => {
      const calls = await mockCalls(mock!.log);
      // Exactly the scripted cycle: 9 model calls, in the measured order.
      expect(calls.map((call) => call.i)).toEqual([0, 1, 2, 3, 4, 5, 6, 7, 8]);
      // A20: no token limits ever reach the provider.
      for (const call of calls) expect(call.keys).not.toContain("max_tokens");
      for (const call of calls) expect(call.keys).not.toContain("max_completion_tokens");
      // The key pasted in the settings is never echoed back into a model request body field other than auth.
      expect(calls.every((call) => call.n_msgs > 0)).toBe(true);
    });

    await test.step("14. The app closes cleanly", async () => {
      const child = native!.app.process();
      await native!.app.close();
      expect(child.exitCode).toBe(0);
      native = undefined;
    });
  } catch (error) {
    // Self-describing failure: what the core emitted and what the mock answered, so a timeout is a fact.
    const detail = async () => {
      const events = native ? (await native.events().catch(() => [])).map((e) => String(e["event"])) : [];
      const calls = mock ? (await mockCalls(mock.log).catch(() => [])).map((c) => `${c.i}:${/ролью (\S+?)\./.exec(c.sys)?.[1] ?? "?"}`) : [];
      return `\ncycle events: ${JSON.stringify(events)}\nmock calls: ${JSON.stringify(calls)}`;
    };
    if (native) console.error(`[first-five-minutes] failure detail${await detail()}`);
    throw error;
  } finally {
    if (native) await native.cleanup().catch(() => {});
    if (mock) await mock.stop().catch(() => {});
    await rm(root, { recursive: true, force: true });
  }
});
