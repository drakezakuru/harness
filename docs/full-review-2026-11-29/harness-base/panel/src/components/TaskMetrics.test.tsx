// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { mockApi, renderPage } from "../test/render";
import TaskMetrics from "./TaskMetrics";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function openReport() {
  const { container } = renderPage(<TaskMetrics />);
  const details = container.querySelector("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
}

test("selects one class and compares its modes without inventing missing numbers", async () => {
  const metrics = {
    tasks: 2, solved: 1, pass_at_1: 0.5, cost_per_solved_usd: 0.25,
    tokens_in_total: 230, tokens_out_total: 0, wall_clock_avg_sec: 30, coordination_share: 0.25,
    cost_unknown_tasks: 1, tokens_unknown_tasks: 0,
  };
  const { calls } = mockApi({ "/api/task-metrics": {
    by_class: [{ task_class: "code", ...metrics }, { task_class: "research", ...metrics }],
    by_model: [{ model: "other", ...metrics }],
    by_class_model: [{ task_class: "code", model: "own/gpt-6.1-sol", ...metrics }],
    mode_comparison: [{ task_class: "code", single: metrics, multi: null }],
  } });
  openReport();
  await screen.findByRole("table", { name: "По классу" });
  fireEvent.change(screen.getByLabelText("Класс"), { target: { value: "code" } });
  const model = within(screen.getByRole("table", { name: "По модели" }));
  expect(model.getByText("own/gpt-6.1-sol")).toBeInTheDocument();
  expect(model.getByText("0,25 (частично)")).toBeInTheDocument();
  expect(model.queryByText("other")).not.toBeInTheDocument();
  const modes = within(screen.getByRole("table", { name: "code: single vs multi" }));
  expect(modes.getByRole("row", { name: /^Single/ })).toHaveTextContent("50");
  expect(modes.getByText("0,25 (частично)")).toBeInTheDocument();
  expect(within(modes.getByRole("row", { name: /^Multi/ })).getAllByText("—")).toHaveLength(8);
  expect(calls).toEqual([{ path: "/api/task-metrics", method: "GET" }]);
});

test("reports API failure instead of presenting it as an empty report", async () => {
  mockApi({});
  openReport();
  expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить метрики задач.");
  expect(screen.queryByRole("table")).not.toBeInTheDocument();
});
