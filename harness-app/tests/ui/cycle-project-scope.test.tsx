// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { DesktopClient } from "../../src/renderer/api/client";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CycleProvider } from "../../src/renderer/cycle/store";
import QuestionCard from "../../src/renderer/cycle/components/QuestionCard";

const folder = "00000000-0000-4000-8000-000000000019";
afterEach(() => { cleanup(); localStorage.clear(); });

it("P019 never carries a custom answer into another question with the same title", async () => {
  const answers: Array<Extract<RpcRequest, { type: "invoke" }>> = [];
  const client = new DesktopClient({
    async rpc(request: RpcRequest): Promise<RpcResponse> {
      if (request.type !== "invoke") throw new Error(`Unexpected ${request.type}`);
      if (request.op === "cycle.status") return { ok: true, data: { ok: true, op: request.op, exitCode: 0, text: "", frames: [{ type: "cycle.status", cycles: [{
        cycle: "c-scope", folderId: folder, session: "same-session", state: "waiting_user", last_seq: 2,
        pending_questions: [
          { question_id: "question-first", text: "Confirm message.txt wording?", options: [], step: 1, branch: "first", source: "root", background: true },
          { question_id: "question-second", text: "Confirm message.txt wording?", options: [], step: 2, branch: "second", source: "root" },
        ],
      }] }] } };
      if (request.op === "cycle.answer") {
        answers.push(request);
        return { ok: true, data: { ok: true, op: request.op, exitCode: 0, text: "", frames: [] } };
      }
      throw new Error(`Unexpected ${request.op}`);
    },
    onEvent: () => () => {},
  });
  render(<LanguageProvider><CycleProvider client={client} initialEngineMode="real" folderId={folder}>
    <QuestionCard />
  </CycleProvider></LanguageProvider>);
  await screen.findByRole("region", { name: "Owner question" });
  const card = () => screen.getByRole("region", { name: "Owner question" });
  const answer = () => within(card()).getByRole<HTMLInputElement>("textbox", { name: "Custom answer…" });
  fireEvent.change(answer(), { target: { value: "This answer belongs only to the first branch" } });
  fireEvent.click(within(card()).getByRole("button", { name: "Next question" }));
  expect(card().textContent).toContain("2/2");
  expect(answer().value).toBe("");
  expect((within(card()).getByRole("button", { name: "Send answer" }) as HTMLButtonElement).disabled).toBe(true);
  expect(answers).toHaveLength(0);
  fireEvent.change(answer(), { target: { value: "Second branch answer" } });
  fireEvent.click(within(card()).getByRole("button", { name: "Send answer" }));
  await waitFor(() => expect(answers).toHaveLength(1));
  expect(answers[0]).toMatchObject({ folderId: folder, params: { cycle: "c-scope", questionId: "question-second", text: "Second branch answer" } });
});
