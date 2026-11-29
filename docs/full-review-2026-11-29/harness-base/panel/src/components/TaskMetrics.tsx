import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { request } from "../api";

type Metrics = {
  tasks: number;
  solved: number;
  pass_at_1: number | null;
  cost_per_solved_usd: number | null;
  tokens_in_total: number | null;
  tokens_out_total: number | null;
  wall_clock_avg_sec: number | null;
  coordination_share: number | null;
};
type Summary = Metrics & { cost_unknown_tasks: number; tokens_unknown_tasks: number };
type Report = {
  by_class: (Summary & { task_class: string })[];
  by_model: (Summary & { model: string })[];
  by_class_model: (Summary & { task_class: string; model: string })[];
  mode_comparison: { task_class: string; single: Summary | null; multi: Summary | null }[];
};

type Row = { key: string; label: string; metrics: Summary | null };
const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 6 });
const share = new Intl.NumberFormat("ru-RU", { style: "percent", maximumFractionDigits: 2 });
const columns: { title: string; field: keyof Metrics; percent?: boolean }[] = [
  { title: "Задачи", field: "tasks" },
  { title: "Решено", field: "solved" },
  { title: "Pass@1", field: "pass_at_1", percent: true },
  { title: "Цена решения, $", field: "cost_per_solved_usd" },
  { title: "Токены входа", field: "tokens_in_total" },
  { title: "Токены выхода", field: "tokens_out_total" },
  { title: "Среднее время, с", field: "wall_clock_avg_sec" },
  { title: "Доля координации", field: "coordination_share", percent: true },
];

function MetricsTable({ title, rows }: { title: string; rows: Row[] }) {
  if (rows.length === 0) return <p>{title}: нет данных.</p>;
  return <div className="overflow-x-auto">
    <table className="w-full text-sm">
      <caption className="text-left font-semibold">{title}</caption>
      <thead><tr><th scope="col">Группа</th>{columns.map(({ title, field }) =>
        <th scope="col" key={field} className="px-2">{title}</th>)}</tr></thead>
      <tbody>{rows.map(({ key, label, metrics }) =>
        <tr key={key}><th scope="row" className="text-left">{label}</th>{columns.map(({ field, percent }) => {
          const value = metrics?.[field];
          const incomplete = field === "cost_per_solved_usd" ? metrics?.cost_unknown_tasks
            : field === "tokens_in_total" || field === "tokens_out_total" ? metrics?.tokens_unknown_tasks : 0;
          return <td key={field} className="px-2 text-right">{value == null ? "—" :
            <>{(percent ? share : number).format(value)}{incomplete ? " (частично)" : ""}</>}</td>;
        })}</tr>)}</tbody>
    </table>
  </div>;
}

function TaskMetricsReport() {
  const [days, setDays] = useState(30);
  const [taskClass, setTaskClass] = useState("");
  const { data, isPending, isError } = useQuery({
    queryKey: ["task-metrics", days],
    queryFn: ({ signal }) => request<Report>(`/api/task-metrics?days=${days}`, { signal }),
    retry: false,
  });
  const selectedClass = data?.by_class.some(row => row.task_class === taskClass) ? taskClass : "";
  return <div className="flex flex-col gap-3">
    <div className="flex flex-wrap gap-3">
      <label>Период <select value={days} onChange={event => setDays(Number(event.target.value))}>
        {[7, 30, 90, 366].map(value => <option key={value} value={value}>{value} дн.</option>)}
      </select></label>
      <label>Класс <select value={selectedClass} onChange={event => setTaskClass(event.target.value)}>
        <option value="">Все классы</option>
        {data?.by_class.map(({ task_class }) => <option key={task_class}>{task_class}</option>)}
      </select></label>
    </div>
    {isPending && <p role="status">Загрузка метрик…</p>}
    {isError && <p role="alert">Не удалось загрузить метрики задач.</p>}
    {data && <>
      <MetricsTable title="По классу" rows={data.by_class.filter(row => !selectedClass || row.task_class === selectedClass)
        .map(row => ({ key: row.task_class, label: row.task_class, metrics: row }))} />
      <MetricsTable title="По модели" rows={(selectedClass
        ? data.by_class_model.filter(row => row.task_class === selectedClass) : data.by_model)
        .map((row, index) => ({ key: `${row.model}:${index}`, label: row.model, metrics: row }))} />
      {data.mode_comparison.filter(row => !selectedClass || row.task_class === selectedClass).map(row =>
        <MetricsTable key={row.task_class} title={`${row.task_class}: single vs multi`} rows={[
          { key: "single", label: "Single", metrics: row.single },
          { key: "multi", label: "Multi", metrics: row.multi },
        ]} />)}
      <p className="text-sm">«—» означает отсутствие данных. Цена и токены учитывают известные значения;
        Pass@1 учитывает только первые попытки.</p>
    </>}
  </div>;
}

export default function TaskMetrics() {
  const [open, setOpen] = useState(false);
  return <details className="card" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>Метрики задач</summary>
    {open && <TaskMetricsReport />}
  </details>;
}
