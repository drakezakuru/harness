// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import App from "../../src/renderer/App";
import { LanguageProvider } from "../../src/renderer/i18n";
import SettingsView from "../../src/renderer/settings/SettingsView";
import { StudioProvider, useStudio } from "../../src/renderer/studio";
import {
  BACKENDS_STORAGE_KEY,
  DEFAULT_LOCAL_BACKEND,
  loadBackendsSnapshot,
  sanitizeBackendsSnapshot,
  useBackendsRegistry,
  validateBackendUrl,
} from "../../src/renderer/studio/backends";
import type { RpcRequest, RpcResponse } from "../../src/shared/ipc";

function SettingsHost() {
  const { openSettings } = useStudio();
  return (
    <>
      <button type="button" onClick={() => openSettings("general")}>
        Open settings
      </button>
      <SettingsView />
    </>
  );
}

function renderSettingsApp() {
  render(
    <LanguageProvider>
      <StudioProvider>
        <SettingsHost />
      </StudioProvider>
    </LanguageProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Open settings" }));
  const view = within(screen.getByRole("dialog", { name: "Settings" }));
  fireEvent.click(view.getByText("Backends and API keys"));
  return view;
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  sessionStorage.clear();
});

describe("S134-01 Backend switcher & per-backend scoping", () => {
  it("validates URLs, rejecting disallowed schemes, embedded credentials, and query/hash secrets", () => {
    expect(validateBackendUrl("http://127.0.0.1:12040")).toEqual({
      ok: true,
      url: "http://127.0.0.1:12040",
    });
    expect(validateBackendUrl("https://eu.sqwidix.example:8443/")).toEqual({
      ok: true,
      url: "https://eu.sqwidix.example:8443",
    });
    expect(validateBackendUrl("https://user:pass@eu.sqwidix.example")).toEqual({
      ok: false,
      errorCode: "embedded_credentials",
    });
    expect(validateBackendUrl("https://secret-token@eu.sqwidix.example")).toEqual({
      ok: false,
      errorCode: "embedded_credentials",
    });
    expect(validateBackendUrl("javascript:alert(1)")).toEqual({
      ok: false,
      errorCode: "disallowed_scheme",
    });
    expect(validateBackendUrl("data:text/html,<script>alert(1)</script>")).toEqual({
      ok: false,
      errorCode: "disallowed_scheme",
    });
    expect(validateBackendUrl("file:///etc/passwd")).toEqual({
      ok: false,
      errorCode: "disallowed_scheme",
    });
    expect(validateBackendUrl("https://eu.sqwidix.example?key=abc")).toEqual({
      ok: false,
      errorCode: "query_or_hash",
    });
    expect(validateBackendUrl("https://eu.sqwidix.example#token=abc")).toEqual({
      ok: false,
      errorCode: "query_or_hash",
    });
  });

  it("isolates settings, LLM, MCP, and automations per backend in the registry hook", () => {
    const { result } = renderHook(() => useBackendsRegistry());
    expect(result.current.activeBackend).toEqual(DEFAULT_LOCAL_BACKEND);

    act(() => {
      result.current.updateScopedSettings({
        approvalMode: "read_only",
        cycleEngineMode: "fake",
        resources: { tasksMax: 96, memoryMaxMib: 1024, cpuQuotaPercent: 50 },
      });
      result.current.setCustomFlag("localFlag", true);
      result.current.updateScopedLlm({ model: "Local notes", baseUrl: "http://127.0.0.1:11434/v1", probeState: "reachable" });
      result.current.toggleScopedMcpTrusted("docs-local");
      result.current.addScopedAutomation({
        id: "local-nightly",
        name: "Local sweep",
        schedule: "0 2 * * *",
        prompt: "Check local status",
        enabled: true,
      });
    });

    act(() => {
      const added = result.current.addBackend({
        id: "remote-eu",
        label: "Remote EU",
        url: "https://eu.sqwidix.example",
        kind: "remote",
      });
      expect(added).toEqual({
        ok: true,
        profile: {
          id: "remote-eu",
          label: "Remote EU",
          url: "https://eu.sqwidix.example",
          kind: "remote",
        },
      });
    });

    expect(result.current.activeBackendId).toBe("remote-eu");
    expect(result.current.activeScope.settings.approvalMode).toBe("ask");
    expect(result.current.activeScope.settings.resources).toEqual({
      tasksMax: 128,
      memoryMaxMib: 2048,
      cpuQuotaPercent: 100,
    });
    expect(result.current.activeScope.settings.customFlags).toEqual({});
    expect(result.current.activeScope.llm).toEqual({
      model: "Local review",
      baseUrl: "",
      probeState: "idle",
    });
    expect(result.current.activeScope.mcp).toEqual([
      { name: "docs-local", transport: "stdio", endpoint: "local-mcp-docs", trusted: false },
    ]);
    expect(result.current.activeScope.automations).toEqual([]);

    act(() => {
      result.current.updateScopedSettings({
        approvalMode: "full",
        cycleEngineMode: "real",
        resources: { tasksMax: 512, memoryMaxMib: 4096, cpuQuotaPercent: 200 },
      });
      result.current.setCustomFlag("euStrict", "v2");
      result.current.updateScopedLlm({
        model: "eu-deepseek-r1",
        baseUrl: "https://llm.eu.sqwidix.example/v1",
        probeState: "unreachable",
        probeStatusCode: 503,
      });
      result.current.addScopedMcpServer({
        name: "eu-catalog",
        transport: "stdio",
        endpoint: "eu-mcp-bin",
        trusted: true,
      });
      result.current.addScopedAutomation({
        id: "eu-audit",
        name: "EU Compliance",
        schedule: "0 8 * * 1",
        prompt: "Audit EU branch",
        enabled: false,
      });
    });

    // Switch back to local and verify local state is completely intact
    act(() => {
      expect(result.current.selectBackend("local")).toBe(true);
    });
    expect(result.current.activeBackendId).toBe("local");
    expect(result.current.activeScope.settings.approvalMode).toBe("read_only");
    expect(result.current.activeScope.settings.cycleEngineMode).toBe("fake");
    expect(result.current.activeScope.settings.resources).toEqual({
      tasksMax: 96,
      memoryMaxMib: 1024,
      cpuQuotaPercent: 50,
    });
    expect(result.current.activeScope.settings.customFlags).toEqual({ localFlag: true });
    expect(result.current.activeScope.llm).toEqual({
      model: "Local notes",
      baseUrl: "http://127.0.0.1:11434/v1",
      probeState: "reachable",
    });
    expect(result.current.activeScope.mcp).toEqual([
      { name: "docs-local", transport: "stdio", endpoint: "local-mcp-docs", trusted: true },
    ]);
    expect(result.current.activeScope.automations).toHaveLength(1);
    expect(result.current.activeScope.automations[0]?.name).toBe("Local sweep");

    // Switch back to remote-eu and verify remote-eu state is preserved
    act(() => {
      expect(result.current.selectBackend("remote-eu")).toBe(true);
    });
    expect(result.current.activeScope.settings.approvalMode).toBe("full");
    expect(result.current.activeScope.settings.customFlags).toEqual({ euStrict: "v2" });
    expect(result.current.activeScope.llm.model).toBe("eu-deepseek-r1");
    expect(result.current.activeScope.mcp.map((m) => m.name)).toEqual(["docs-local", "eu-catalog"]);
    expect(result.current.activeScope.automations[0]?.name).toBe("EU Compliance");

    // Removing local is forbidden; removing remote-eu switches back to local
    act(() => {
      expect(result.current.removeBackend("local")).toBe(false);
      expect(result.current.removeBackend("remote-eu")).toBe(true);
    });
    expect(result.current.activeBackendId).toBe("local");
  });

  it("adds and switches backends in UI, isolates settings/LLM/MCP/automations, and keeps keys memory-only", () => {
    const dialog = renderSettingsApp();
    const backendSelect = dialog.getByRole("combobox", { name: "Active backend" }) as HTMLSelectElement;
    expect(backendSelect.value).toBe("local");

    // Configure local MCP, custom flag, automation, LLM, and permission mode
    fireEvent.change(dialog.getByRole("textbox", { name: "Flag name" }), { target: { value: "localOnlyFlag" } });
    fireEvent.click(dialog.getByRole("button", { name: "Set flag" }));
    expect(dialog.getByText("localOnlyFlag")).toBeTruthy();

    fireEvent.change(dialog.getByRole("textbox", { name: "Automation name" }), { target: { value: "Local Morning Check" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "Automation prompt" }), { target: { value: "Check local repo" } });
    fireEvent.click(dialog.getByRole("button", { name: "Add automation" }));
    expect(dialog.getByText("Local Morning Check")).toBeTruthy();

    fireEvent.click(dialog.getByRole("tab", { name: "Models & keys" }));
    // 0.1.4.6: the backend switcher is a collapsed block above every settings page.
    if (!dialog.getByRole("combobox", { name: "Active backend" })) {
      fireEvent.click(dialog.getByText("Backends and API keys"));
    }
    fireEvent.change(dialog.getByRole("combobox", { name: "Permission mode" }), { target: { value: "read_only" } });
    fireEvent.change(dialog.getByRole("combobox", { name: "Model" }), { target: { value: "Local notes" } });

    fireEvent.click(dialog.getByRole("tab", { name: "Tools" }));
    // 0.1.4.6: the backend switcher is a collapsed block above every settings page.
    if (!dialog.getByRole("combobox", { name: "Active backend" })) {
      fireEvent.click(dialog.getByText("Backends and API keys"));
    }
    fireEvent.click(dialog.getByRole("button", { name: "Enable" }));
    expect(dialog.getByRole("button", { name: "Enabled" })).toBeTruthy();

    // Enter a secret key for local (screen-only, password input)
    const keyInput = dialog.getByLabelText("Backend API key") as HTMLInputElement;
    expect(keyInput.type).toBe("password");
    const localSecret = "sqw_local_secret_98765";
    fireEvent.change(keyInput, { target: { value: localSecret } });
    expect(dialog.getByText("Key in memory")).toBeTruthy();

    // Add remote-eu backend
    fireEvent.click(dialog.getByRole("button", { name: "Add backend" }));
    fireEvent.change(dialog.getByRole("textbox", { name: "Backend ID" }), { target: { value: "remote-eu" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "Backend label" }), { target: { value: "Remote EU" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "Backend URL" }), { target: { value: "https://eu.sqwidix.example" } });
    fireEvent.click(dialog.getByRole("button", { name: "Save backend" }));

    expect(backendSelect.value).toBe("remote-eu");
    // Switching to remote-eu isolates the key input!
    expect((dialog.getByLabelText("Backend API key") as HTMLInputElement).value).toBe("");
    expect(dialog.getByText("No key")).toBeTruthy();

    const remoteSecret = "sqw_eu_secret_abcdef";
    fireEvent.change(dialog.getByLabelText("Backend API key"), { target: { value: remoteSecret } });
    expect((dialog.getByLabelText("Backend API key") as HTMLInputElement).value).toBe(remoteSecret);
    expect(dialog.getByText("Key in memory")).toBeTruthy();

    // Mutate remote-eu MCP, Model, Flags, and Automations
    expect(dialog.getByRole("button", { name: "Enable" })).toBeTruthy(); // remote-eu docs-local is still disabled
    fireEvent.change(dialog.getByRole("textbox", { name: "MCP server name" }), { target: { value: "eu-mcp" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "MCP endpoint" }), { target: { value: "eu-mcp-bin" } });
    fireEvent.click(dialog.getByRole("button", { name: "Add MCP server" }));
    expect(dialog.getByText("eu-mcp")).toBeTruthy();

    fireEvent.click(dialog.getByRole("tab", { name: "Models & keys" }));
    expect((dialog.getByRole("combobox", { name: "Permission mode" }) as HTMLSelectElement).value).toBe("ask");
    fireEvent.change(dialog.getByRole("combobox", { name: "Permission mode" }), { target: { value: "full" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "Scoped model ID" }), { target: { value: "eu-coder-v2" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "LLM Base URL override" }), { target: { value: "https://llm.eu.sqwidix.example/v1" } });
    fireEvent.change(dialog.getByRole("combobox", { name: "LLM probe state" }), { target: { value: "reachable" } });
    fireEvent.click(dialog.getByRole("button", { name: "Save LLM scope" }));

    fireEvent.click(dialog.getByRole("tab", { name: "General & appearance" }));
    // 0.1.4.6: the backend switcher is a collapsed block above every settings page.
    if (!dialog.getByRole("combobox", { name: "Active backend" })) {
      fireEvent.click(dialog.getByText("Backends and API keys"));
    }
    expect(dialog.queryByText("localOnlyFlag")).toBeNull();
    expect(dialog.queryByText("Local Morning Check")).toBeNull();
    fireEvent.change(dialog.getByRole("textbox", { name: "Flag name" }), { target: { value: "euRemoteFlag" } });
    fireEvent.click(dialog.getByRole("button", { name: "Set flag" }));
    fireEvent.change(dialog.getByRole("textbox", { name: "Automation name" }), { target: { value: "EU Nightly" } });
    fireEvent.click(dialog.getByRole("button", { name: "Add automation" }));
    expect(dialog.getByText("euRemoteFlag")).toBeTruthy();
    expect(dialog.getByText("EU Nightly")).toBeTruthy();

    // Verify zero secrets ever hit localStorage, sessionStorage, or URL
    const allLocalStorage = JSON.stringify(localStorage);
    const allSessionStorage = JSON.stringify(sessionStorage);
    expect(allLocalStorage).not.toContain(localSecret);
    expect(allLocalStorage).not.toContain(remoteSecret);
    expect(allSessionStorage).not.toContain(localSecret);
    expect(allSessionStorage).not.toContain(remoteSecret);
    expect(window.location.href).not.toContain(localSecret);
    expect(window.location.href).not.toContain(remoteSecret);

    // Switch back to local and verify exact restoration of local's key and scoped settings
    fireEvent.change(backendSelect, { target: { value: "local" } });
    expect((dialog.getByLabelText("Backend API key") as HTMLInputElement).value).toBe(localSecret);
    expect(dialog.getByText("localOnlyFlag")).toBeTruthy();
    expect(dialog.getByText("Local Morning Check")).toBeTruthy();
    expect(dialog.queryByText("euRemoteFlag")).toBeNull();
    expect(dialog.queryByText("EU Nightly")).toBeNull();

    fireEvent.click(dialog.getByRole("tab", { name: "Models & keys" }));
    expect((dialog.getByRole("combobox", { name: "Permission mode" }) as HTMLSelectElement).value).toBe("read_only");
    expect((dialog.getByRole("combobox", { name: "Model" }) as HTMLSelectElement).value).toBe("Local notes");
    expect((dialog.getByRole("textbox", { name: "LLM Base URL override" }) as HTMLInputElement).value).toBe("");

    fireEvent.click(dialog.getByRole("tab", { name: "Tools" }));
    expect(dialog.getByRole("button", { name: "Enabled" })).toBeTruthy();
    expect(dialog.queryByText("eu-mcp")).toBeNull();

    // Clear local key and verify remote-eu key remains isolated until cleared
    fireEvent.click(dialog.getByRole("button", { name: "Clear key" }));
    expect((dialog.getByLabelText("Backend API key") as HTMLInputElement).value).toBe("");
    expect(dialog.getByText("No key")).toBeTruthy();

    fireEvent.change(backendSelect, { target: { value: "remote-eu" } });
    expect((dialog.getByLabelText("Backend API key") as HTMLInputElement).value).toBe(remoteSecret);
    fireEvent.click(dialog.getByRole("button", { name: "Clear key" }));
    expect((dialog.getByLabelText("Backend API key") as HTMLInputElement).value).toBe("");
    expect(dialog.getByText("No key")).toBeTruthy();
  });

  it("rejects invalid backend URLs in the UI add-backend form", () => {
    const dialog = renderSettingsApp();
    fireEvent.click(dialog.getByRole("button", { name: "Add backend" }));

    fireEvent.change(dialog.getByRole("textbox", { name: "Backend ID" }), { target: { value: "bad-creds" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "Backend label" }), { target: { value: "Bad Creds" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "Backend URL" }), { target: { value: "https://user:pass@eu.sqwidix.example" } });
    fireEvent.click(dialog.getByRole("button", { name: "Save backend" }));

    expect(dialog.getByRole("alert").textContent).toMatch(/credentials/i);
    const select = dialog.getByRole("combobox", { name: "Active backend" }) as HTMLSelectElement;
    expect(Array.from(select.options).map((o) => o.value)).toEqual(["local"]);

    fireEvent.change(dialog.getByRole("textbox", { name: "Backend URL" }), { target: { value: "javascript:alert(1)" } });
    fireEvent.click(dialog.getByRole("button", { name: "Save backend" }));
    expect(dialog.getByRole("alert").textContent).toMatch(/http:\/\/ and https:\/\//i);
    expect(Array.from(select.options).map((o) => o.value)).toEqual(["local"]);
  });

  it("strips any unexpected credential fields when loading or sanitizing stored backend snapshots", () => {
    const malicious = {
      activeBackendId: "local",
      profiles: [
        { id: "local", label: "Local Sqwidix", url: "http://127.0.0.1:12040", kind: "local", apiKey: "leaked", token: "tok" },
        { id: "bad", label: "Bad", url: "https://user:pass@bad.invalid", kind: "remote" },
      ],
      scopes: {
        local: {
          settings: { approvalMode: "ask", cycleEngineMode: "fake", backendKey: "secret" },
          llm: { model: "Local review", baseUrl: "javascript:alert(1)", apiKey: "secret2" },
        },
      },
    };
    localStorage.setItem(BACKENDS_STORAGE_KEY, JSON.stringify(malicious));
    const loaded = loadBackendsSnapshot();
    expect(loaded.snapshot.profiles).toHaveLength(1);
    expect(loaded.snapshot.profiles[0]).toEqual(DEFAULT_LOCAL_BACKEND);
    expect(loaded.snapshot.scopes.local?.llm.baseUrl).toBe("");
    expect(JSON.stringify(sanitizeBackendsSnapshot(malicious))).not.toContain("secret");
    expect(JSON.stringify(sanitizeBackendsSnapshot(malicious))).not.toContain("leaked");
  });

  it("scopes real cycle engine mode per backend in full App", async () => {
    const rpc = async (r: RpcRequest): Promise<RpcResponse> => {
      if (r.type === "app.info") return { ok: true, data: { version: "1", platform: "linux", profile: "missing", operations: [] } };
      if (r.type === "folder.list") return { ok: true, data: [{ id: "f1", name: "Repo" }] };
      if (r.type === "invoke" && r.op === "cycle.status") return { ok: true, data: { ok: true, op: r.op, exitCode: 0, frames: [{ type: r.op, cycles: [] }], text: "" } };
      throw new Error(`Unexpected RPC: ${r.type}`);
    };
    render(<App desktop={{ rpc, onEvent: () => () => {} }} />);
    await screen.findByText("Repo", { selector: ".hc-folder" });
    fireEvent.click(screen.getByRole("button", { name: "Settings" }));
    const dialog = within(await screen.findByRole("dialog", { name: "Settings" }));

    const realCycles = dialog.getByRole("checkbox", { name: "Use real cycles" }) as HTMLInputElement;
    expect(realCycles.checked).toBe(false);

    // Add remote-eu and enable real cycles only on remote-eu
    fireEvent.click(dialog.getByRole("button", { name: "Add backend" }));
    fireEvent.change(dialog.getByRole("textbox", { name: "Backend ID" }), { target: { value: "remote-eu" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "Backend label" }), { target: { value: "Remote EU" } });
    fireEvent.change(dialog.getByRole("textbox", { name: "Backend URL" }), { target: { value: "https://eu.sqwidix.example" } });
    fireEvent.click(dialog.getByRole("button", { name: "Save backend" }));

    fireEvent.click(realCycles);
    expect(realCycles.checked).toBe(true);

    // Switching back to local keeps local on fake (false)
    fireEvent.change(dialog.getByRole("combobox", { name: "Active backend" }), { target: { value: "local" } });
    expect(realCycles.checked).toBe(false);
    expect(localStorage.getItem("sqwidix:cycles_real")).not.toBe("true");
  });
});
