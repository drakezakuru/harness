import { describe, expect, it } from "vitest";
import { buildCommand, contract, ContractError } from "../src/shared/contract";
import { parseRequest } from "../src/shared/ipc";

const ctx = { config: "/tmp/profile.toml", keyFile: "/tmp/id", knownHosts: "/tmp/kh" };

describe("bridge contract", () => {
  it("pins the operation set and exit codes", () => {
    expect(contract.version).toBe(1);
    expect(Object.keys(contract.operations)).toEqual(expect.arrayContaining([
      "doctor", "task.run", "task.steer", "task.follow", "sync.preview", "sync.upload",
      "sync.download", "sync.diff", "sync.apply", "sync.rollback", "server.status", "server.check",
    ]));
    expect(contract.exitCodes).toEqual({ 0: "ok", 1: "partial", 2: "usage", 3: "conflict", 4: "unavailable", 5: "auth", 6: "unknown", 130: "interrupted" });
  });

  it("expands an argv array without ever leaving a shell", () => {
    const built = buildCommand("sync.apply", { stagingId: "run-1", files: ["a.py", "b/c.txt"] }, ctx);
    expect(built.argv).toEqual(["sync", "apply", "--json", "--config", ctx.config, "--staging-id", "run-1", "--files", "a.py", "b/c.txt"]);
    expect(built.stdin).toBeUndefined();
  });

  it("takes the prompt from stdin, never from argv", () => {
    const built = buildCommand("task.run", { commandId: "00000000-0000-0000-0000-0000000000a1", prompt: "сделай задачу" }, ctx);
    expect(built.stdin).toBe("сделай задачу");
    expect(built.argv).not.toContain("сделай задачу");
    expect(built.argv).toContain("-");
  });

  it("refuses unknown operations, parameters and traversal paths", () => {
    expect(() => buildCommand("run", {}, ctx)).toThrow(ContractError);
    expect(() => buildCommand("sync.preview", { evil: "1" }, ctx)).toThrow(ContractError);
    expect(() => buildCommand("sync.apply", { stagingId: "s", files: ["../etc/passwd"] }, ctx)).toThrow(ContractError);
  });
});

describe("IPC boundary", () => {
  it("accepts only typed fields", () => {
    expect(parseRequest({ type: "invoke", op: "sync.preview" })).toMatchObject({ type: "invoke", op: "sync.preview" });
    expect(() => parseRequest({ type: "invoke", op: "sync.preview", exec: "rm -rf /" })).toThrow(ContractError);
    expect(() => parseRequest({ type: "invoke", op: "task.follow" })).toThrow(ContractError); // stream vs one-shot
  });
});
