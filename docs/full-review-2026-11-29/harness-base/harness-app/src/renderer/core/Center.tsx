// Center pane: the section screen plus the two workspace flows the owner drives explicitly —
// Preview→Upload (with progress) and Download→Diff. The diff tab uses the same guarded renderer for both directions.
import { useState } from "react";
import { useWorkspace } from "../workspace";
import { DiffViewer } from "../components/DiffViewer";
import { CatalogScreen, ChatScreen, FinanceScreen, FindingsScreen, PlanScreen, ServersScreen, TasksScreen } from "../screens";

function screenFor(section: string) {
  switch (section) {
    case "Главный чат": return <ChatScreen />;
    case "План": return <PlanScreen />;
    case "Задачи и дерево": return <TasksScreen />;
    case "Находки": return <FindingsScreen />;
    case "Feed": case "Feeds": return <FindingsScreen />;
    case "Usage": case "Токены": case "Бюджет": case "Keys": case "Модели": return <FinanceScreen />;
    case "Монитор роя": case "Очередь": case "roy_nodes": case "Службы": case "Rollback": return <ServersScreen />;
    case "Субагенты": case "Asks": case "Approvals": case "Посты и Telegram": return <CatalogScreen title={section} area="" />;
    default: return <CatalogScreen title={section} area="" />;
  }
}

export default function Center() {
  const { section, preview, upload, download, loading, error, diff, progress, info } = useWorkspace();
  const [tab, setTab] = useState<"screen" | "diff">("screen");
  const [stagingId, setStagingId] = useState("");
  const [runId, setRunId] = useState("");
  const active = progress.filter((row) => row.state === "running");

  return (
    <main className="center" aria-label="Chat, plan and diff inspector">
      <header className="workspace-head">
        <div><h1>{section}</h1><span className="badge">{info?.profile === "configured" ? "workspace готов" : "SSH профиль не задан"}</span></div>
        <nav className="tabs" aria-label="центр">
          <button type="button" aria-current={tab === "screen" ? "true" : undefined} onClick={() => setTab("screen")}>Экран</button>
          <button type="button" aria-current={tab === "diff" ? "true" : undefined} onClick={() => setTab("diff")}>Diff {diff.length ? `(${diff.length})` : ""}</button>
        </nav>
      </header>
      <div className="workspace-flows">
        <button type="button" disabled={loading} onClick={() => void preview()}>Preview</button>
        <button type="button" disabled={loading} onClick={() => void upload()}>Upload</button>
        <form className="download-form" onSubmit={(e) => {
          e.preventDefault();
          if (stagingId.trim() && runId.trim()) void download(stagingId.trim(), runId.trim());
        }}>
          <input aria-label="staging id" placeholder="staging id" value={stagingId} onChange={(e) => setStagingId(e.target.value)} />
          <input aria-label="run id" placeholder="run uuid" value={runId} onChange={(e) => setRunId(e.target.value)} />
          <button type="submit" disabled={loading}>Download & Diff</button>
        </form>
      </div>
      {active.map((row) => <div className="progress" key={`${row.flowId}-${row.step}`}>{row.flow}: {row.step} …</div>)}
      {error && <p className="error" role="alert">{error}</p>}
      {tab === "diff" ? <DiffViewer title="Diff инспектор" /> : screenFor(section)}
    </main>
  );
}
