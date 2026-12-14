"""Pure-stdlib Linux seccomp-BPF filter builder, evaluator, and self-check (`H08-S08-10`, `H08-S09-02`).

Constructs standard `struct sock_filter` / `struct sock_fprog` classic BPF programs
for `x86_64` and `aarch64` without third-party dependencies.

Profiles:
- ``no_network``: allows ``AF_UNIX`` sockets, blocks ``AF_INET``/``AF_INET6`` and
  high-risk syscalls (``io_uring_setup``, ``io_uring_enter``, ``io_uring_register``,
  ``ptrace``, ``process_vm_readv``, ``pidfd_getfd``).
- ``private_loopback``: paired with ``bwrap`` private loopback mode; allows
  ``AF_INET``/``AF_INET6`` while blocking host ``AF_UNIX`` sockets and
  ``io_uring_*`` / ``ptrace`` / ``process_vm_readv`` / ``pidfd_getfd``.
"""

from __future__ import annotations

import argparse
import ctypes
import errno as errno_mod
import os
import platform
import struct
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

SeccompProfileName = Literal["no_network", "private_loopback"]

SECCOMP_FAIL_CLOSED_EXIT_CODE = 126

# Classic BPF opcodes (Linux <linux/filter.h>)
BPF_LD = 0x00
BPF_W = 0x00
BPF_ABS = 0x20
BPF_JMP = 0x05
BPF_JEQ = 0x10
BPF_K = 0x00
BPF_RET = 0x06

BPF_LD_W_ABS = BPF_LD | BPF_W | BPF_ABS
BPF_JMP_JEQ_K = BPF_JMP | BPF_JEQ | BPF_K
BPF_RET_K = BPF_RET | BPF_K

# Seccomp return actions (Linux <linux/seccomp.h>)
SECCOMP_RET_KILL_PROCESS = 0x80000000
SECCOMP_RET_ERRNO = 0x00050000
SECCOMP_RET_ALLOW = 0x7FFF0000
SECCOMP_RET_ACTION_FULL = 0xFFFF0000
SECCOMP_RET_DATA = 0x0000FFFF

# prctl constants (Linux <linux/prctl.h>)
PR_SET_SECCOMP = 22
PR_SET_NO_NEW_PRIVS = 38
SECCOMP_MODE_FILTER = 2

# Audit architecture constants (Linux <linux/audit.h>)
AUDIT_ARCH_X86_64 = 0xC000003E
AUDIT_ARCH_AARCH64 = 0xC00000B7

ARCH_AUDIT_MAP: dict[str, int] = {
    "x86_64": AUDIT_ARCH_X86_64,
    "aarch64": AUDIT_ARCH_AARCH64,
}

# Socket address families (Linux <sys/socket.h>)
AF_UNIX = 1
AF_INET = 2
AF_INET6 = 10

# struct seccomp_data field offsets (little-endian 64-bit Linux ABI)
SECCOMP_DATA_NR_OFFSET = 0
SECCOMP_DATA_ARCH_OFFSET = 4
SECCOMP_DATA_IP_OFFSET = 8
SECCOMP_DATA_ARGS0_OFFSET = 16

SOCK_FILTER_STRUCT = struct.Struct("=HBBI")

# Syscall numbers for x86_64 and aarch64 Linux ABIs
SYSCALL_TABLES: dict[str, dict[str, int]] = {
    "x86_64": {
        "read": 0,
        "write": 1,
        "socket": 41,
        "connect": 42,
        "bind": 49,
        "socketpair": 53,
        "ptrace": 101,
        "process_vm_readv": 310,
        "io_uring_setup": 425,
        "io_uring_enter": 426,
        "io_uring_register": 427,
        "pidfd_getfd": 438,
    },
    "aarch64": {
        "read": 63,
        "write": 64,
        "ptrace": 117,
        "socket": 198,
        "socketpair": 199,
        "bind": 200,
        "connect": 203,
        "process_vm_readv": 270,
        "io_uring_setup": 425,
        "io_uring_enter": 426,
        "io_uring_register": 427,
        "pidfd_getfd": 438,
    },
}

BLOCKED_HIGH_RISK_SYSCALLS: tuple[str, ...] = (
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
    "ptrace",
    "process_vm_readv",
    "pidfd_getfd",
)

VALID_PROFILES: frozenset[str] = frozenset({"no_network", "private_loopback"})


class SeccompError(RuntimeError):
    """Fail-closed seccomp installation or validation error."""

    def __init__(self, message: str, *, exit_code: int = SECCOMP_FAIL_CLOSED_EXIT_CODE) -> None:
        super().__init__(message)
        self.exit_code = int(exit_code)


@dataclass(frozen=True)
class SockFilter:
    """Single classic BPF instruction (`struct sock_filter`)."""

    code: int
    jt: int
    jf: int
    k: int

    def pack(self) -> bytes:
        if not (0 <= self.code <= 0xFFFF):
            raise ValueError(f"invalid BPF code: {self.code:#x}")
        if not (0 <= self.jt <= 0xFF and 0 <= self.jf <= 0xFF):
            raise ValueError(f"invalid BPF jump offset: jt={self.jt}, jf={self.jf}")
        if not (0 <= self.k <= 0xFFFFFFFF):
            raise ValueError(f"invalid BPF k operand: {self.k:#x}")
        return SOCK_FILTER_STRUCT.pack(self.code, self.jt, self.jf, self.k)


class _CSockFilter(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_uint16),
        ("jt", ctypes.c_uint8),
        ("jf", ctypes.c_uint8),
        ("k", ctypes.c_uint32),
    ]


class _CSockFprog(ctypes.Structure):
    _fields_ = [
        ("len", ctypes.c_uint16),
        ("filter", ctypes.POINTER(_CSockFilter)),
    ]


@dataclass(frozen=True)
class SeccompProgram:
    """Compiled seccomp-BPF program with metadata and binary serialization."""

    profile: str
    arch: str
    audit_arch: int
    deny_errno: int
    instructions: tuple[SockFilter, ...]

    def to_bytes(self) -> bytes:
        """Pack instructions into raw `struct sock_filter[]` bytes (for `bwrap --seccomp` or `prctl`)."""
        return b"".join(insn.pack() for insn in self.instructions)

    def to_sock_fprog(self) -> tuple[_CSockFprog, ctypes.Array[_CSockFilter]]:
        """Build ctypes `struct sock_fprog` and backing filter array (caller must keep array alive)."""
        count = len(self.instructions)
        arr_type = _CSockFilter * count
        arr = arr_type(
            *(_CSockFilter(insn.code, insn.jt, insn.jf, insn.k) for insn in self.instructions)
        )
        fprog = _CSockFprog(len=count, filter=ctypes.cast(arr, ctypes.POINTER(_CSockFilter)))
        return fprog, arr

    def pack_sock_fprog_header(self) -> bytes:
        """Pack a portable `(len, byte_length)` descriptor for inspection/debugging."""
        return struct.pack("=HI", len(self.instructions), len(self.instructions) * SOCK_FILTER_STRUCT.size)


@dataclass(frozen=True)
class SeccompCheckCase:
    """Single syscall evaluation check inside `SeccompCheckResult`."""

    label: str
    expected_allow: bool
    actual_action: int
    passed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "expected_allow": self.expected_allow,
            "actual_action": self.actual_action,
            "passed": self.passed,
        }


@dataclass(frozen=True)
class SeccompCheckResult:
    """Result of `self_check_seccomp_filter`."""

    ok: bool
    profile: str
    arch: str
    instruction_count: int
    byte_size: int
    cases: tuple[SeccompCheckCase, ...]
    errors: tuple[str, ...]
    exit_code: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "profile": self.profile,
            "arch": self.arch,
            "instruction_count": self.instruction_count,
            "byte_size": self.byte_size,
            "cases": [c.as_dict() for c in self.cases],
            "errors": list(self.errors),
            "exit_code": self.exit_code,
        }


def normalize_arch(arch: str | None = None) -> str:
    """Normalize machine architecture name to ``'x86_64'`` or ``'aarch64'``."""
    raw = (arch or platform.machine() or "").strip().lower()
    if raw in ("x86_64", "amd64"):
        return "x86_64"
    if raw in ("aarch64", "arm64"):
        return "aarch64"
    raise SeccompError(
        f"unsupported seccomp architecture: {raw!r} (supported: x86_64, aarch64)",
        exit_code=SECCOMP_FAIL_CLOSED_EXIT_CODE,
    )


def _assemble_seccomp_bpf(
    *,
    audit_arch: int,
    blocked_syscalls: Sequence[int],
    socket_syscalls: Sequence[int],
    blocked_domains: Sequence[int],
    deny_errno: int,
) -> tuple[SockFilter, ...]:
    """Assemble a verified classic BPF program with exact jump offsets."""
    # Emit symbolic entries: ("insn", code, jt, jf, k) | ("jeq", k, target_label) | ("label", name)
    items: list[tuple[Any, ...]] = [
        ("insn", BPF_LD_W_ABS, 0, 0, SECCOMP_DATA_ARCH_OFFSET),
        ("insn", BPF_JMP_JEQ_K, 1, 0, audit_arch),
        ("insn", BPF_RET_K, 0, 0, SECCOMP_RET_KILL_PROCESS),
        ("insn", BPF_LD_W_ABS, 0, 0, SECCOMP_DATA_NR_OFFSET),
    ]
    for nr in blocked_syscalls:
        items.append(("jeq", nr, "deny"))
    for nr in socket_syscalls:
        items.append(("jeq", nr, "check_domain"))
    items.append(("insn", BPF_RET_K, 0, 0, SECCOMP_RET_ALLOW))

    items.append(("label", "check_domain"))
    items.append(("insn", BPF_LD_W_ABS, 0, 0, SECCOMP_DATA_ARGS0_OFFSET))
    for dom in blocked_domains:
        items.append(("jeq", dom, "deny"))
    items.append(("insn", BPF_RET_K, 0, 0, SECCOMP_RET_ALLOW))

    items.append(("label", "deny"))
    items.append(("insn", BPF_RET_K, 0, 0, SECCOMP_RET_ERRNO | (deny_errno & SECCOMP_RET_DATA)))

    # Pass 1: resolve label indices
    labels: dict[str, int] = {}
    pc = 0
    for item in items:
        if item[0] == "label":
            labels[item[1]] = pc
        else:
            pc += 1

    # Pass 2: materialize SockFilter instructions
    insns: list[SockFilter] = []
    pc = 0
    for item in items:
        kind = item[0]
        if kind == "label":
            continue
        if kind == "insn":
            _, code, jt, jf, k = item
            insns.append(SockFilter(code=code, jt=jt, jf=jf, k=k))
        elif kind == "jeq":
            _, k, target = item
            target_pc = labels[target]
            jump = target_pc - (pc + 1)
            if not (0 <= jump <= 0xFF):
                raise SeccompError(f"BPF jump offset out of range: {jump}")
            insns.append(SockFilter(code=BPF_JMP_JEQ_K, jt=jump, jf=0, k=k))
        pc += 1
    return tuple(insns)


def compile_seccomp_bpf(
    profile: SeccompProfileName | str = "no_network",
    *,
    arch: str | None = None,
    deny_errno: int = errno_mod.EPERM,
) -> SeccompProgram:
    """Compile a seccomp-BPF program for ``profile`` and ``arch``.

    Supported profiles:
    - ``no_network``: allows ``AF_UNIX``, blocks ``AF_INET``/``AF_INET6`` and
      ``io_uring_setup``/``io_uring_enter``/``io_uring_register``/``ptrace``/
      ``process_vm_readv``/``pidfd_getfd``.
    - ``private_loopback``: allows ``AF_INET``/``AF_INET6``, blocks host ``AF_UNIX``
      and ``io_uring_*``/``ptrace``/``process_vm_readv``/``pidfd_getfd``.
    """
    if profile not in VALID_PROFILES:
        raise SeccompError(
            f"unknown seccomp profile: {profile!r} (expected one of {sorted(VALID_PROFILES)})",
            exit_code=SECCOMP_FAIL_CLOSED_EXIT_CODE,
        )
    norm_arch = normalize_arch(arch)
    table = SYSCALL_TABLES[norm_arch]
    audit_arch = ARCH_AUDIT_MAP[norm_arch]

    blocked_syscalls = [table[name] for name in BLOCKED_HIGH_RISK_SYSCALLS]
    socket_syscalls = [table["socket"], table["socketpair"]]

    if profile == "no_network":
        blocked_domains = (AF_INET, AF_INET6)
    else:  # private_loopback
        blocked_domains = (AF_UNIX,)

    insns = _assemble_seccomp_bpf(
        audit_arch=audit_arch,
        blocked_syscalls=blocked_syscalls,
        socket_syscalls=socket_syscalls,
        blocked_domains=blocked_domains,
        deny_errno=int(deny_errno),
    )
    return SeccompProgram(
        profile=profile,
        arch=norm_arch,
        audit_arch=audit_arch,
        deny_errno=int(deny_errno),
        instructions=insns,
    )


def evaluate_bpf_program(
    program: SeccompProgram | Sequence[SockFilter],
    *,
    arch: int,
    nr: int,
    args: Sequence[int] = (),
) -> int:
    """Deterministic pure-Python classic BPF VM evaluator for `struct seccomp_data`."""
    insns = program.instructions if isinstance(program, SeccompProgram) else tuple(program)
    if not insns:
        raise SeccompError("empty BPF program")

    padded_args = list(args)[:6] + [0] * max(0, 6 - len(args))
    seccomp_data = struct.pack(
        "=IIQ6Q",
        nr & 0xFFFFFFFF,
        arch & 0xFFFFFFFF,
        0,
        *(a & 0xFFFFFFFFFFFFFFFF for a in padded_args),
    )

    acc = 0
    pc = 0
    steps = 0
    max_steps = len(insns) * 2 + 16
    while 0 <= pc < len(insns):
        steps += 1
        if steps > max_steps:
            raise SeccompError("BPF evaluation exceeded instruction limit")
        insn = insns[pc]
        if insn.code == BPF_LD_W_ABS:
            if insn.k + 4 > len(seccomp_data):
                raise SeccompError(f"BPF LD_W_ABS out of bounds: offset={insn.k}")
            (acc,) = struct.unpack_from("=I", seccomp_data, insn.k)
            pc += 1
        elif insn.code == BPF_JMP_JEQ_K:
            offset = insn.jt if acc == insn.k else insn.jf
            pc += 1 + offset
        elif insn.code == BPF_RET_K:
            return insn.k
        else:
            raise SeccompError(f"unsupported BPF opcode in evaluator: {insn.code:#x}")
    raise SeccompError(f"BPF program fell off end at pc={pc}")


def install_seccomp_filter(
    profile: SeccompProfileName | str = "no_network",
    *,
    arch: str | None = None,
    strict: bool = True,
    deny_errno: int = errno_mod.EPERM,
    prctl_fn: Any | None = None,
) -> SeccompProgram | None:
    """Install a compiled seccomp-BPF filter into the current process via `prctl`.

    Under ``strict=True`` (fail-closed), raises :class:`SeccompError` with
    ``exit_code == 126`` whenever installation fails or the host is unsupported.
    Under ``strict=False``, returns ``None`` if unsupported or installation fails.
    """
    if sys.platform != "linux" and prctl_fn is None:
        if strict:
            raise SeccompError(
                f"seccomp-BPF requires Linux (current platform: {sys.platform})",
                exit_code=SECCOMP_FAIL_CLOSED_EXIT_CODE,
            )
        return None

    try:
        program = compile_seccomp_bpf(profile, arch=arch, deny_errno=deny_errno)
    except SeccompError:
        if strict:
            raise
        return None

    fprog, _backing_array = program.to_sock_fprog()

    if prctl_fn is None:
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            c_prctl = libc.prctl
            c_prctl.argtypes = [
                ctypes.c_int,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
                ctypes.c_ulong,
            ]
            c_prctl.restype = ctypes.c_int
        except OSError as exc:
            if strict:
                raise SeccompError(
                    f"failed to load libc prctl: {exc}",
                    exit_code=SECCOMP_FAIL_CLOSED_EXIT_CODE,
                ) from exc
            return None

        def _invoke_prctl(option: int, arg2: int, arg3: int) -> tuple[int, int]:
            ctypes.set_errno(0)
            rc = int(c_prctl(option, arg2, arg3, 0, 0))
            return rc, ctypes.get_errno()
    else:
        def _invoke_prctl(option: int, arg2: int, arg3: int) -> tuple[int, int]:
            res = prctl_fn(option, arg2, arg3)
            if isinstance(res, tuple):
                return int(res[0]), int(res[1])
            return int(res), 0

    rc1, err1 = _invoke_prctl(PR_SET_NO_NEW_PRIVS, 1, 0)
    if rc1 != 0:
        if strict:
            raise SeccompError(
                f"prctl(PR_SET_NO_NEW_PRIVS) failed: rc={rc1}, errno={err1}",
                exit_code=SECCOMP_FAIL_CLOSED_EXIT_CODE,
            )
        return None

    rc2, err2 = _invoke_prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.addressof(fprog))
    if rc2 != 0:
        if strict:
            raise SeccompError(
                f"prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER) failed: rc={rc2}, errno={err2}",
                exit_code=SECCOMP_FAIL_CLOSED_EXIT_CODE,
            )
        return None

    return program


def self_check_seccomp_filter(
    profile: SeccompProfileName | str = "no_network",
    *,
    arch: str | None = None,
    deny_errno: int = errno_mod.EPERM,
) -> SeccompCheckResult:
    """Self-test BPF bytecode generation, binary packing, and policy verdicts."""
    errors: list[str] = []
    cases: list[SeccompCheckCase] = []
    try:
        program = compile_seccomp_bpf(profile, arch=arch, deny_errno=deny_errno)
    except SeccompError as exc:
        return SeccompCheckResult(
            ok=False,
            profile=str(profile),
            arch=str(arch or platform.machine()),
            instruction_count=0,
            byte_size=0,
            cases=(),
            errors=(str(exc),),
            exit_code=SECCOMP_FAIL_CLOSED_EXIT_CODE,
        )

    raw = program.to_bytes()
    expected_bytes = len(program.instructions) * SOCK_FILTER_STRUCT.size
    if len(raw) != expected_bytes:
        errors.append(f"packed byte length mismatch: {len(raw)} != {expected_bytes}")

    # Verify ctypes sock_fprog construction succeeds
    try:
        fprog, _arr = program.to_sock_fprog()
        if fprog.len != len(program.instructions):
            errors.append(f"sock_fprog.len mismatch: {fprog.len} != {len(program.instructions)}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"sock_fprog construction failed: {exc}")

    table = SYSCALL_TABLES[program.arch]
    expected_deny = SECCOMP_RET_ERRNO | (deny_errno & SECCOMP_RET_DATA)

    vectors: list[tuple[str, int, int, tuple[int, ...], bool, int]] = [
        ("wrong_arch_killed", 0x40000003, table["read"], (), False, SECCOMP_RET_KILL_PROCESS),
        ("read_allowed", program.audit_arch, table["read"], (), True, SECCOMP_RET_ALLOW),
        ("write_allowed", program.audit_arch, table["write"], (), True, SECCOMP_RET_ALLOW),
    ]
    for name in BLOCKED_HIGH_RISK_SYSCALLS:
        vectors.append((f"{name}_blocked", program.audit_arch, table[name], (), False, expected_deny))

    if profile == "no_network":
        vectors.extend([
            ("socket_AF_UNIX_allowed", program.audit_arch, table["socket"], (AF_UNIX,), True, SECCOMP_RET_ALLOW),
            ("socket_AF_INET_blocked", program.audit_arch, table["socket"], (AF_INET,), False, expected_deny),
            ("socket_AF_INET6_blocked", program.audit_arch, table["socket"], (AF_INET6,), False, expected_deny),
            ("socketpair_AF_UNIX_allowed", program.audit_arch, table["socketpair"], (AF_UNIX,), True, SECCOMP_RET_ALLOW),
            ("socketpair_AF_INET_blocked", program.audit_arch, table["socketpair"], (AF_INET,), False, expected_deny),
        ])
    else:  # private_loopback
        vectors.extend([
            ("socket_AF_INET_allowed", program.audit_arch, table["socket"], (AF_INET,), True, SECCOMP_RET_ALLOW),
            ("socket_AF_INET6_allowed", program.audit_arch, table["socket"], (AF_INET6,), True, SECCOMP_RET_ALLOW),
            ("socket_AF_UNIX_blocked", program.audit_arch, table["socket"], (AF_UNIX,), False, expected_deny),
            ("socketpair_AF_UNIX_blocked", program.audit_arch, table["socketpair"], (AF_UNIX,), False, expected_deny),
        ])

    for label, v_arch, v_nr, v_args, expect_allow, expect_action in vectors:
        try:
            actual = evaluate_bpf_program(program, arch=v_arch, nr=v_nr, args=v_args)
            passed = actual == expect_action
            if not passed:
                errors.append(f"case {label}: expected {expect_action:#x}, got {actual:#x}")
            cases.append(SeccompCheckCase(label=label, expected_allow=expect_allow, actual_action=actual, passed=passed))
        except SeccompError as exc:
            errors.append(f"case {label} raised: {exc}")
            cases.append(SeccompCheckCase(label=label, expected_allow=expect_allow, actual_action=0, passed=False))

    ok = not errors
    return SeccompCheckResult(
        ok=ok,
        profile=program.profile,
        arch=program.arch,
        instruction_count=len(program.instructions),
        byte_size=len(raw),
        cases=tuple(cases),
        errors=tuple(errors),
        exit_code=0 if ok else SECCOMP_FAIL_CLOSED_EXIT_CODE,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint supporting ``--check`` self-test with fail-closed exit code 126."""
    parser = argparse.ArgumentParser(description="Sqwidix seccomp-BPF filter helper")
    parser.add_argument("--check", action="store_true", help="Run seccomp-BPF self-check")
    parser.add_argument("--profile", default="no_network", help="Seccomp profile name")
    parser.add_argument("--arch", default=None, help="Target architecture (x86_64 or aarch64)")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.check:
        res = self_check_seccomp_filter(profile=args.profile, arch=args.arch)
        if not res.ok:
            sys.stderr.write(f"seccomp self-check failed: {'; '.join(res.errors)}\n")
            return SECCOMP_FAIL_CLOSED_EXIT_CODE
        sys.stdout.write(
            f"seccomp self-check OK: profile={res.profile} arch={res.arch} "
            f"insns={res.instruction_count} bytes={res.byte_size}\n"
        )
        return 0

    try:
        compile_seccomp_bpf(profile=args.profile, arch=args.arch)
        return 0
    except SeccompError as exc:
        sys.stderr.write(f"seccomp error: {exc}\n")
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
