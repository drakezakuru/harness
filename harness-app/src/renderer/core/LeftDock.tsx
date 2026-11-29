// Left dock: bound local folders, workspace sync actions, doctor and the parity-section navigator.
import type { AppInfo } from "../../shared/ipc";
import { SECTIONS } from "../App";
import { useWorkspace } from "../workspace";

export default function LeftDock({ info }: { info: AppInfo | null }) {
  const { folders, folderId, section, setSection, chooseFolder, forgetFolder, preview, upload, doctorCheck, doctor, loading, progress, permissionMode } = useWorkspace();
  const active = progress.filter((row) => row.state === "running");
  return (
    <aside className="dock" aria-label="Workspace and server dock">
      <div className="dock-folders">
        <h2>Workspace</h2>
        {folders.length === 0 && <p className="muted">Папка ПК ещё не привязана</p>}
        {folders.map((folder) => (
          <div className={`folder ${folder.id === folderId ? "active" : ""}`} key={folder.id}>
            <span className="folder-name" title={folder.id}>{folder.name}</span>
            <button type="button" aria-label={`забыть ${folder.name}`} onClick={() => void forgetFolder(folder.id)}>×</button>
          </div>
        ))}
        <button type="button" disabled={loading} onClick={() => void chooseFolder()}>Выбрать папку</button>
        <div className="row-actions">
          <button type="button" disabled={loading || !folderId} onClick={() => void preview()}>Preview</button>
          <button type="button" disabled={loading || !folderId} onClick={() => void upload()}>Upload</button>
          <button type="button" disabled={loading} onClick={() => void doctorCheck()}>Doctor</button>
        </div>
        {active.length > 0 && <small>синхронизация: {active.map((row) => row.step).join(", ")}</small>}
        {doctor && <small role="status">doctor: {doctor.ok ? "ok" : doctor.error?.message} · {doctor.frames.length} кадров</small>}
        {info && <small>{info.profile === "configured" ? "SSH-профиль подключён" : "SSH-профиль не задан"} · {info.cli} · {permissionMode}</small>}
      </div>
      <nav className="sections" aria-label="Parity sections">
        {SECTIONS.map((group) => (
          <div className="section-group" key={group.group}>
            <h3>{group.group}</h3>
            {group.items.map((item) => (
              <button type="button" key={item} aria-current={section === item ? "page" : undefined}
                onClick={() => setSection(item)}>{item}</button>
            ))}
          </div>
        ))}
      </nav>
    </aside>
  );
}
