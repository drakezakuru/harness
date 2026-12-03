// Center pane: Agent | IDE switcher, theme & permission badges, interactive reply cards, and workspace flows.
import { useState } from "react";
import { useWorkspace } from "../workspace";
import { permissionLabel } from "../../shared/permissions";
import { DiffViewer } from "../components/DiffViewer";
import { InteractiveReplyCard, type InteractiveCardData } from "../components/InteractiveReplyCard";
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
  const {
    section, preview, upload, download, loading, error, diff, progress, info,
    uiMode, setUiMode, theme, toggleTheme, permissionMode, swarmStatus, events, send,
  } = useWorkspace();
  const [tab, setTab] = useState<"screen" | "diff">("screen");
  const [stagingId, setStagingId] = useState("");
  const [runId, setRunId] = useState("");
  const active = progress.filter((row) => row.state === "running");

  const interactiveCards: InteractiveCardData[] = events
    .filter((ev) => ev.kind === "frame" && ev.frame.kind === "interactive_card")
    .map((ev) => (ev.kind === "frame" ? (ev.frame as unknown as InteractiveCardData) : null))
    .filter((c): c is InteractiveCardData => Boolean(c));

  const showDiff = tab === "diff";

  return (
    <main className="center" aria-label="Chat, plan and diff inspector">
      <header className="workspace-head">
        <div className="head-title">
          <h1>{section}</h1>
          <span className="badge">{info?.profile === "configured" ? "workspace готов" : "SSH профиль не задан"}</span>
          <span className="badge" aria-label="режим разрешений">режим: {permissionLabel(permissionMode, "ru")}</span>
          <span className="badge ok" aria-label="статус роя">рой: {swarmStatus}</span>
        </div>
        <div className="head-controls">
          <div className="mode-switch" role="group" aria-label="Режим интерфейса">
            <button
              type="button"
              aria-pressed={uiMode === "agent"}
              onClick={() => { setUiMode("agent"); setTab("screen"); }}
            >
              Agent
            </button>
            <button
              type="button"
              aria-pressed={uiMode === "ide"}
              onClick={() => { setUiMode("ide"); }}
            >
              IDE
            </button>
          </div>
          <button type="button" onClick={toggleTheme} aria-label="Переключить тему">
            {theme === "dark" ? "Светлая тема" : "Тёмная тема"}
          </button>
          <nav className="tabs" aria-label="центр">
            <button type="button" aria-current={tab === "screen" ? "true" : undefined} onClick={() => setTab("screen")}>Экран</button>
            <button type="button" aria-current={tab === "diff" ? "true" : undefined} onClick={() => setTab("diff")}>Diff {diff.length ? `(${diff.length})` : ""}</button>
          </nav>
        </div>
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
      {uiMode === "agent" && !showDiff && interactiveCards.map((card, idx) => (
        <InteractiveReplyCard
          key={`${card.title}-${idx}`}
          card={card}
          onAction={(payload) => { void send(payload); }}
        />
      ))}
      {showDiff ? <DiffViewer title="Diff инспектор" /> : (
        <>
          {uiMode === "ide" && diff.length > 0 && <DiffViewer title="Изменения в workspace" />}
          {screenFor(section)}
        </>
      )}
    </main>
  );
}
