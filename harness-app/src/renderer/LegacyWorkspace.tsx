// Full three-pane Workspace/IDE shell. Sections are the parity navigator; their screens live in ./screens.
// No renderer code can build a CLI command, address a route or pick a path — all of that is behind the typed IPC bridge.
import type { DesktopApiLike } from "./api";
import LeftDock from "./core/LeftDock";
import Center from "./core/Center";
import RightInspector from "./core/RightInspector";
import { WorkspaceProvider, useWorkspace } from "./workspace";

export const SECTIONS = [
  { group: "Оперативная работа", items: ["Главный чат", "План", "Задачи и дерево", "Субагенты", "Asks", "Approvals"] },
  { group: "Разведка и халява", items: ["Находки", "Feed", "Feeds", "Посты и Telegram"] },
  { group: "Деньги и модели", items: ["Usage", "Токены", "Бюджет", "Keys", "Модели"] },
  { group: "Рой и серверы", items: ["Монитор роя", "Очередь", "roy_nodes", "Службы", "Rollback"] },
] as const;

function Shell() {
  const { info } = useWorkspace();
  return (
    <div className="workspace">
      <LeftDock info={info} />
      <Center />
      <RightInspector />
    </div>
  );
}

export default function App({ desktop }: { desktop?: DesktopApiLike }) {
  const api = desktop ?? (globalThis.window?.harnessDesktop as DesktopApiLike | undefined);
  if (!api) return <div className="fatal">Десктопный мост недоступен: window.harnessDesktop не задан.</div>;
  return <WorkspaceProvider desktop={api}><Shell /></WorkspaceProvider>;
}
