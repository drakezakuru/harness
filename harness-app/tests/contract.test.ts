import { describe, expect, it } from "vitest";
import { buildCommand, contract, ContractError, parsePermissionMode } from "../src/shared/contract";
import { parseRequest } from "../src/shared/ipc";

const ctx = { config: "/tmp/profile.toml", keyFile: "/tmp/id", knownHosts: "/tmp/kh", workspace: "/tmp/work" };

describe("bridge contract v2", () => {
  it("pins the operation set, version 2 metadata, and exit codes", () => {
    expect(contract.version).toBe(2);
    expect(Object.keys(contract.operations)).toEqual(
      expect.arrayContaining([
        "doctor", "task.run", "task.steer", "task.follow", "sync.preview", "sync.upload",
        "sync.download", "sync.diff", "sync.apply", "sync.rollback", "server.status", "server.check",
        "cycle.grant", "cycle.start", "cycle.steer", "cycle.stop", "cycle.status", "cycle.follow",
        "cycle.answer", "cycle.permission", "cycle.stopAll", "cycle.diff", "cycle.rollbackPreview",
        "cycle.rollback", "cycle.export", "diagnostics.bundle", "mcp.testConnection", "roles.save",
        "commands.list", "commands.preview",
      ]),
    );
    expect(contract.exitCodes).toEqual({
      0: "ok", 1: "partial", 2: "usage", 3: "conflict", 4: "unavailable", 5: "auth", 6: "unknown", 130: "interrupted",
    });
  });

  it("provides a validation rule for every declared operation parameter", () => {
    const missing = Object.entries(contract.operations).flatMap(([op, spec]) =>
      [...(spec.params ?? []), ...(spec.optionalParams ?? [])]
        .filter((param) => !Object.hasOwn(contract.params, param))
        .map((param) => `${op}.${param}`),
    );
    expect(missing).toEqual([]);
  });

  it("expands an argv array without ever leaving a shell and injects workspace strictly from BuildContext", () => {
    const built = buildCommand("sync.apply", { stagingId: "run-1", files: ["a.py", "b/c.txt"] }, ctx);
    expect(built.argv).toEqual(["sync", "apply", "--json", "--config", ctx.config, "--staging-id", "run-1", "--files", "a.py", "b/c.txt"]);
    expect(built.stdin).toBeUndefined();

    const search = buildCommand("code.search", { text: "AgentLoop" }, ctx);
    expect(search.argv).toEqual(["code-search", "AgentLoop", "--json", "--workdir", ctx.workspace]);
    expect(() => buildCommand("code.search", { text: "AgentLoop" }, { config: ctx.config })).toThrow(ContractError);
  });

  it("takes the prompt from stdin on task.run and starts cycle.start via harness sidecar without --detach", () => {
    const built = buildCommand("task.run", { commandId: "00000000-0000-0000-0000-0000000000a1", prompt: "сделай задачу" }, ctx);
    expect(built.stdin).toBe("сделай задачу");
    expect(built.argv).not.toContain("сделай задачу");
    expect(built.argv).toContain("-");

    const sidecar = buildCommand(
      "cycle.start",
      { text: "Check cycle", approval: "careful", phase: "build", budget: { seconds: 600 } },
      ctx,
    );
    expect(sidecar.argv).toEqual(["sidecar", "--json", "--config", ctx.config, "--cycle-profile", "advanced"]);
    expect(sidecar.argv).not.toContain("--detach");
  });

  it("refuses unknown operations, parameters, traversal paths, secrets, and unknown permissions", () => {
    expect(() => buildCommand("run" as never, {}, ctx)).toThrow(ContractError);
    expect(() => buildCommand("sync.preview", { evil: "1" }, ctx)).toThrow(ContractError);
    expect(() => buildCommand("sync.apply", { stagingId: "s", files: ["../etc/passwd"] }, ctx)).toThrow(ContractError);
    expect(() => buildCommand("sync.apply", { stagingId: "s", files: [".env"] }, ctx)).toThrow(ContractError);
    expect(() => buildCommand("sync.apply", { stagingId: "s", files: [".git/config"] }, ctx)).toThrow(ContractError);
    expect(() => parsePermissionMode("never")).toThrow(ContractError);
    expect(() => parsePermissionMode("Local")).toThrow(ContractError);
  });
});

describe("IPC boundary", () => {
  it("accepts only typed fields", () => {
    expect(parseRequest({ type: "invoke", op: "sync.preview" })).toMatchObject({ type: "invoke", op: "sync.preview" });
    expect(() => parseRequest({ type: "invoke", op: "sync.preview", exec: "rm -rf /" })).toThrow(ContractError);
    expect(() => parseRequest({ type: "invoke", op: "task.follow" })).toThrow(ContractError);
    expect(() => parseRequest({ type: "auth.set", password: "secret" })).toThrow(ContractError);
  });
});
