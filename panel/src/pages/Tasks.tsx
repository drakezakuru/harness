import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { ApiError, cancelTask, createTask, listTasks, type Task } from "../api";
import { readGoalFile } from "../goalFile";
import { taskTree } from "../taskTree";
import Setup from "./Setup";
import { useSwarmCommand } from "../components/useSwarmCommand";
import SwarmCommandStatus from "../components/SwarmCommandStatus";
import TaskMetrics from "../components/TaskMetrics";

const STATE_TEXT: Record<Task["state"], string> = {
  queued: "в очереди", starting: "запускается", running: "работает", waiting: "ждёт ответа",
  paused: "на паузе", done: "готово", failed: "ошибка", cancelled: "отменена",
};
const WATCHDOG_TEXT: Record<string, string> = { hung: "не отвечает", unknown: "состояние неизвестно" };
const ACTIVE = new Set<Task["state"]>(["queued", "starting", "running", "waiting", "paused"]);

export function TaskComposer() {
  const client = useQueryClient();
  type Payload = { goal: string; role: "auto" | "recruiter" };
  const creation = useSwarmCommand<Payload>("create-backend-task", (payload, id) => createTask(payload.goal, id, payload.role), () => { void client.invalidateQueries({ queryKey: ["tasks"] }); });
  const [goal, setGoal] = useState(() => creation.intent?.payload.goal ?? "");
  const [fileError, setFileError] = useState<string | null>(null);
  const [recruit, setRecruit] = useState(() => creation.intent?.payload.role === "recruiter");
  const create = creation.execute;
  const locked = !!creation.intent;

  async function pickFile(file: File | undefined) {
    if (!file || locked) return;
    try {
      const text = await readGoalFile(file);
      if (!client.getQueryData(["swarm-command-intent", "create-backend-task"])) setGoal(text);
      setFileError(null);
    } catch (error) {
      setFileError(error instanceof Error ? error.message : "Не удалось прочитать файл.");
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (goal.trim() && !create.isPending && (!locked || creation.retryReady)) create.mutate({ goal: goal.trim(), role: recruit ? "recruiter" : "auto" }, { onSuccess: result => { if (result.status === "completed") setGoal(""); } });
  }

  return (
    <section className="flex flex-col gap-4">
      <Setup />
      <form onSubmit={submit} className="card flex flex-col gap-3">
        <label className="form-group" style={{ marginBottom: 0 }}>
          <span className="form-label">Что сделать</span>
          <textarea
            required
            disabled={locked}
            rows={3}
            value={goal}
            onChange={(e) => { if (!locked) setGoal(e.target.value); }}
            className="textarea"
          />
        </label>
        <div className="flex flex-wrap items-end gap-3">
          <label className="form-group" style={{ marginBottom: 0 }}>
            <span className="form-hint">Или файл .txt / .md (до 16 КБ, текст станет задачей)</span>
            <input
              type="file"
              disabled={locked}
              accept=".txt,.md,text/plain,text/markdown"
              onChange={(e) => {
                void pickFile(e.target.files?.[0]);
                e.target.value = "";
              }}
            />
          </label>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" disabled={locked} checked={recruit} onChange={(e) => { if (!locked) setRecruit(e.target.checked); }} />
            <span>Раздать рекрутеру (до 6 исполнителей, итог — на ревью)</span>
          </label>
          <span className="flex-1" />
          <button disabled={create.isPending || (locked && !creation.retryReady)} className="btn primary">
            Создать
          </button>
        </div>
        {fileError && <p role="alert" className="alert danger">{fileError}</p>}
      </form>
      {create.error && <p role="alert" className="alert danger">{create.error instanceof ApiError ? create.error.message : "Ошибка"}</p>}
      <SwarmCommandStatus unresolved={locked} retryReady={creation.retryReady} receipt={creation.receipt} checking={creation.reconcile.isPending || create.isPending} error={creation.reconcile.isError} onReconcile={() => creation.reconcile.mutate(undefined, { onSuccess: result => { if (result?.status === "completed") setGoal(""); } })} />
    </section>
  );
}

export default function Tasks() {
  const client = useQueryClient();
  const tasks = useQuery({ queryKey: ["tasks"], queryFn: listTasks });
  const cancel = useMutation({
    mutationFn: ({ task, subtree }: { task: Task; subtree: boolean }) => cancelTask(task, subtree),
    onSettled: () => void client.invalidateQueries({ queryKey: ["tasks"] }),
  });
  return (<section className="flex flex-col gap-4">
      <h1>Задачи</h1>
      <TaskComposer />
      <TaskMetrics />
      {tasks.isPending && <p role="status" className="skel p-4">Загрузка…</p>}
      {tasks.isError && <p role="alert" className="alert danger">Не удалось загрузить задачи.</p>}
      {tasks.data && tasks.data.items.length === 0 && <p className="empty">Задач пока нет.</p>}
      <ul className="t-list card m-0 list-none p-0">
        {taskTree(tasks.data?.items ?? []).map(({ task, depth, hasChildren }) => (
          <li key={task.task_id} className="t-row flex-wrap" style={depth ? { paddingLeft: `${Math.min(depth, 3) * 16}px` } : undefined}>
            <Link to={`/tasks/${task.task_id}`} className="mono text-sm underline" style={{ color: "var(--brand)" }}>{task.task_id.slice(0, 8)}</Link>
            {task.goal_preview && <span className="t-goal min-w-0 max-w-prose break-words">{task.goal_preview}</span>}
            <span className="chip">{task.role}</span>
            <span className={`t-state ${task.state}`}><span className="t-dot" aria-hidden="true" />{task.state === "waiting" && task.wait?.reason === "children" ? "ждёт подзадачи" : STATE_TEXT[task.state]}</span>
            {task.watchdog !== "ok" && <span className="chip warn">{WATCHDOG_TEXT[task.watchdog] ?? task.watchdog}</span>}
            <span className="flex-1" />
            {ACTIVE.has(task.state) && (
              <>
                {hasChildren && (
                  <button onClick={() => cancel.mutate({ task, subtree: true })} className="btn outline small">
                    Снять ветку
                  </button>
                )}
                <button onClick={() => cancel.mutate({ task, subtree: false })} className="btn outline small">
                  Снять
                </button>
              </>
            )}
          </li>
        ))}
      </ul>
      {cancel.error && <p role="alert" className="alert danger">Не удалось снять задачу: {cancel.error instanceof ApiError && cancel.error.code === "stale_revision" ? "данные устарели, обновите" : "ошибка"}.</p>}
    </section>
  );
}
