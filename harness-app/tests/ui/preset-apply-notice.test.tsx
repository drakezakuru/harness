// @vitest-environment jsdom
// W046-04: applying a preset reports truthfully. The Desktop bridge cannot open the core session that
// `presets.apply` creates (contract 4 has no `session.open`), and the web preview has no core at all —
// so the notice must never claim that a session was opened, nor that the preview created one.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import App from "../../src/renderer/App";
import { messages } from "../../src/renderer/i18n/messages";

const notice = () => document.querySelector(".st-notice [role='status']")?.textContent ?? "";
const frame = (op: string, fields: Record<string, unknown>): RpcResponse => ({ ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" } });
const folder = { id: "a3557a15-d28c-40dc-9cef-0920afc35747", name: "Demo repo" };
const preset = { slug: "release-review", name: "Ревью релиза · полный контекст", createdAt: "2026-12-13T10:00:00Z", source: { sessionId: "s", turn: 42 },
  layers: { conversation: { included: true, mode: "full" } }, secretsPolicy: "refs_only", untrusted: false };

afterEach(() => { cleanup(); localStorage.clear(); });

it("the web preview says that no session was created when a preset card is applied", async () => {
  localStorage.setItem("harness.studio.language.v1", "ru");
  render(<App desktop={undefined} />);
  // The demo cards are the preview's own list; nothing crosses a bridge here.
  const card = (await screen.findAllByRole("button", { name: /Ночной рефакторинг/ }))[0]!;
  await act(async () => { fireEvent.click(card); });
  await waitFor(() => expect(notice()).not.toBe(""));
  expect(notice()).toBe(messages["presets.previewApplied"].ru);
  expect(notice()).not.toMatch(/создана/);
});

it("a native apply switches the window to the created session thread and reports it", async () => {
  localStorage.setItem("harness.studio.language.v1", "ru");
  const calls: RpcRequest[] = [];
  const desktop = {
    async rpc(r: RpcRequest): Promise<RpcResponse> {
      calls.push(r);
      if (r.type === "app.info") return { ok: true, data: { version: "1", profile: "missing", platform: "linux", operations: [] } };
      if (r.type === "folder.list") return { ok: true, data: [folder] };
      if (r.type === "confirm.request" && r.op === "presets.apply") return { ok: true, data: { confirmed: true, confirmationId: "ok-1" } };
      if (r.type === "invoke" && r.op === "presets.list") return frame(r.op, { presets: [preset] });
      if (r.type === "invoke" && r.op === "presets.apply") return frame(r.op, { slug: preset.slug, session: "sess-1", warnings: [] });
      throw new Error(`unexpected ${r.type} ${"op" in r ? r.op : ""}`);
    },
    onEvent: () => () => {},
  };
  render(<App desktop={desktop} />);
  // The sidebar group is the only preset entry once a project folder is bound; the card list shows it too.
  const cards = await screen.findByRole("region", { name: messages["presets.title"].ru });
  await waitFor(() => expect(within(cards).getAllByRole("button")).toHaveLength(1));
  await act(async () => { fireEvent.click(within(cards).getAllByRole("button")[0]!); });
  await waitFor(() => expect(notice()).toContain("sess-1"));
  // Contract 4 as is: a native confirmation, then the apply in the bound folder. No other operation.
  expect(calls.filter(c => "op" in c && c.op === "presets.apply").map(c => c.type)).toEqual(["confirm.request", "invoke"]);
  // W047-12: the window switches to a session thread linked to the created session id.
  expect(notice()).toContain("sess-1");
  expect(notice()).toContain("Переключено на сессию sess-1");
  expect(await screen.findByRole("heading", { name: preset.name })).toBeTruthy();
});
