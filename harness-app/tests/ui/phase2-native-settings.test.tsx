// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../../src/renderer/App";
import type { RpcRequest, RpcResponse } from "../../src/shared/ipc";

const folder = { id: "a3557a15-d28c-40dc-9cef-0920afc35747", name: "Demo repo" };
const keySelection = "b325fc8e-bc70-4f97-ad23-f8d3f1e53bc9";
const frame = (op: string, fields: Record<string, unknown> = {}): RpcResponse => ({ ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" } });
const workspaceItems: Record<string, unknown[]> = {
  skills: [{ name: "local-setup", description: "Local source", sha256: "0123456789abcdef", trusted: false }],
  hooks: [{ id: "hook-real", event: "SessionStart", matcher: "workspace-start", sha256: "0123456789abcdef", trusted: true, onError: "block" }],
  mcp: [
    { name: "internal-docs", transport: "stdio", endpoint: "Local process (not run)", trusted: false },
    { name: "legacy-http-item", transport: "http", endpoint: "https://legacy.example.invalid", trusted: false },
  ],
  subagents: [{ name: "workspace-reviewer", description: "Workspace role description", model: "", readOnly: true, injectAgentsMd: true, prompt: "Review this workspace." }],
  "data-memory": [{ id: "fact-real", key: "workspace-style", value: "Use existing conventions", quote: "Follow conventions", sourcePath: "docs/guide.md" }],
};
function mockedApp(respond: (r: RpcRequest) => RpcResponse) {
  const rpc = vi.fn(async (r: RpcRequest): Promise<RpcResponse> => {
    if (r.type === "app.info") return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [] } };
    if (r.type === "folder.list") return { ok: true, data: [folder] };
    return respond(r);
  });
  render(<App desktop={{ rpc, onEvent: () => () => {} }} />);
  return rpc;
}
async function openSettings() {
  await screen.findByText(folder.name, { selector: ".hc-folder" });
  fireEvent.click(screen.getByRole("button", { name: "Settings" }));
  return within(await screen.findByRole("dialog", { name: "Settings" }));
}
afterEach(() => { cleanup(); localStorage.clear(); });

// 0.1.4.6 window-mode settings (13 pages): Skills, Hooks and Commands share the agent group; the workspace
// facts are on «Memory» and the diagnostics bundle on «Nodes and diagnostics».
it("loads the native Settings views and uses confirmed host actions instead of demo state", async () => {
  const rpc = mockedApp(r => {
    if (r.type === "confirm.request") return { ok: true, data: { confirmed: true, confirmationId: "owner-confirmed" } };
    if (r.type !== "invoke") throw new Error(`unexpected request: ${r.type}`);
    switch (r.op) {
      case "workspace.settings": {
        const section = String(r.params?.settingsSection);
        return frame(r.op, { section, items: workspaceItems[section], ...(section === "mcp" ? {
          probes: [{ name: "remote-docs", endpoint: "https://mcp.example.invalid", mode: "probe_only" }],
        } : {}) });
      }
      case "mcp.testConnection": return frame(r.op, { server: "remote-docs", mode: "probe_only", status: "probe_succeeded" });
      case "commands.list": return frame(r.op, { commands: [{ name: "workspace-note", preview: "Local command" }] });
      case "commands.preview": return frame(r.op, { command: "workspace-note", preview: "Desk host expanded the preview", untrusted: true });
      case "roles.save": return frame(r.op, { role: "workspace-new", saved: true });
      case "diagnostics.bundle": return frame(r.op, { redacted: true, id: "diag-local", sizeBytes: 64 });
      default: throw new Error(`unexpected ${r.op}`);
    }
  });
  const dialog = await openSettings();
  const tab = (name: string) => fireEvent.click(dialog.getByRole("tab", { name }));
  tab("Skills and plugins");
  expect(await dialog.findByText("local-setup")).toBeTruthy();
  expect(dialog.queryByText("bugfix-triage")).toBeNull();
  expect(dialog.queryByRole("button", { name: "Trust sha256" })).toBeNull();
  // One page carries both sections of the agent group since 0.1.4.6.
  tab("Hooks and commands"); expect(await dialog.findByText("SessionStart")).toBeTruthy();
  tab("MCP servers"); expect(await dialog.findByText("internal-docs")).toBeTruthy();
  expect(dialog.queryByText("legacy-http-item")).toBeNull();
  expect(dialog.getByRole("heading", { name: "HTTP connectivity probes (probe only)" })).toBeTruthy();
  expect(dialog.getByText("remote-docs")).toBeTruthy();
  expect(dialog.queryByRole("button", { name: /internal-docs/ })).toBeNull();
  fireEvent.click(dialog.getByRole("button", { name: "Probe connection: remote-docs" }));
  expect(await dialog.findByText(/remote-docs: initialize responded.*No MCP tools were run/)).toBeTruthy();
  expect(dialog.getByRole("status").textContent).not.toContain("connected");
  tab("Hooks and commands"); expect(await dialog.findByText("/workspace-note")).toBeTruthy();
  fireEvent.change(dialog.getByRole("textbox", { name: "Preview arguments" }), { target: { value: "docs" } });
  fireEvent.click(dialog.getByRole("button", { name: "Preview" }));
  expect(await dialog.findByText("Desk host expanded the preview")).toBeTruthy();
  tab("Subagents"); expect(await dialog.findByText("Workspace role description")).toBeTruthy();
  fireEvent.change(dialog.getByRole("textbox", { name: "Workspace role name" }), { target: { value: "workspace-new" } });
  fireEvent.click(dialog.getByRole("button", { name: "Save role" }));
  expect(await dialog.findByText(/Workspace role saved/)).toBeTruthy();
  tab("Memory"); expect(await dialog.findByText("workspace-style")).toBeTruthy();
  expect(dialog.queryByRole("button", { name: "Remove" })).toBeNull();
  tab("Nodes and diagnostics");
  fireEvent.click(await dialog.findByRole("button", { name: "Create diagnostics bundle" }));
  expect(await dialog.findByText(/diag-local/)).toBeTruthy();
  // Every section shown was asked for; hooks and commands are two sections of one page (commands arrive through
  // `commands.list`), and «Memory» and «Nodes and diagnostics» both read the one `data-memory` inventory.
  const scoped = rpc.mock.calls.flatMap(([r]) => r.type === "invoke" && r.op === "workspace.settings" ? [r] : []);
  const sections = scoped.map(r => r.params?.settingsSection);
  expect(sections.slice(0, 2)).toEqual(["skills", "hooks"]);
  for (const section of ["skills", "hooks", "mcp", "subagents", "data-memory"]) {
    expect(sections, `workspace.settings was asked for ${section}`).toContain(section);
  }
  expect(rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op: "commands.list", folderId: folder.id }));
  expect(scoped.every(r => r.folderId === folder.id)).toBe(true);
  for (const op of ["mcp.testConnection", "roles.save", "diagnostics.bundle"]) {
    expect(rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "confirm.request", op, folderId: folder.id }));
    expect(rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op, folderId: folder.id, confirmationId: "owner-confirmed" }));
  }
  expect(rpc).toHaveBeenCalledWith(expect.objectContaining({ type: "invoke", op: "commands.preview", folderId: folder.id, params: { commandName: "workspace-note", argsText: "docs" } }));
});

it("onboards with an opaque key-file selection and enables real mode only through General Settings", async () => {
  const rpc = mockedApp(r => {
    if (r.type !== "invoke") throw new Error(`unexpected request: ${r.type}`);
    switch (r.op) {
      case "model.get": return frame(r.op, { baseUrl: "", model: "", hasKeyFile: false, keyFileName: null });
      case "model.pickKey": return frame(r.op, { modelKeyId: keySelection, keyFileName: "synthetic.key" });
      case "model.test": return frame(r.op, { reachable: false, statusCode: 401 });
      case "model.save": return frame(r.op, { baseUrl: "https://provider.invalid/v1", model: "mock-model", hasKeyFile: true, keyFileName: "synthetic.key" });
      case "cycle.status": return frame(r.op, { cycles: [] });
      default: throw new Error(`unexpected ${r.op}`);
    }
  });
  const dialog = await openSettings();
  expect(rpc.mock.calls.map(([r]) => r.type).sort()).toEqual(["app.info", "folder.list"]);
  fireEvent.click(dialog.getByRole("button", { name: "Configure model" }));
  fireEvent.change(await dialog.findByRole("textbox", { name: "Base URL" }), { target: { value: "https://provider.invalid/v1" } });
  fireEvent.change(dialog.getByRole("textbox", { name: "Model ID" }), { target: { value: "mock-model" } });
  fireEvent.click(dialog.getByRole("button", { name: "Choose key file" }));
  expect(await dialog.findByText("synthetic.key")).toBeTruthy();
  fireEvent.click(dialog.getByRole("button", { name: "Test model" }));
  expect((await dialog.findByRole("alert")).textContent).toContain("HTTP 401");
  fireEvent.click(dialog.getByRole("button", { name: "Save model" }));
  expect(await dialog.findByText("Model profile saved.")).toBeTruthy();
  for (const op of ["model.test", "model.save"]) {
    expect(rpc).toHaveBeenCalledWith({ type: "invoke", op, params: { baseUrl: "https://provider.invalid/v1", model: "mock-model", modelKeyId: keySelection } });
  }
  fireEvent.click(dialog.getByRole("tab", { name: "General" }));
  fireEvent.click(dialog.getByRole("checkbox", { name: "Use real cycles" }));
  await waitFor(() => expect(rpc).toHaveBeenCalledWith({ type: "invoke", op: "cycle.status", params: {} }));
  expect(localStorage.getItem("sqwidix:cycles_real")).toBe("true");
  expect(JSON.stringify(localStorage)).not.toContain(keySelection);
});
