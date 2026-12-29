"""Server self-install with a fake SSH remote: idempotency, rollback, key pinning, no cloud keys."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from sqwidix.cli import main
from sqwidix.self_install import (
    MODE_SELF_INSTALL,
    InstallTarget,
    ManagedFile,
    SelfInstaller,
    SelfInstallError,
    build_plan,
    contains_cloud_key,
    default_manifest,
)
from sqwidix.sync_transport import TransportError

WS = "/srv/harness-worker"


def _known_hosts(host: str, raw_key: bytes) -> tuple[str, str]:
    b64 = base64.b64encode(raw_key).decode("ascii")
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(raw_key).digest()).decode("ascii").rstrip("=")
    return f"{host} ssh-ed25519 {b64}", fp


KEY_BLOB = b"self-install-fake-ed25519-public-key-0001"
KNOWN_LINE, FINGERPRINT = _known_hosts("198.51.100.7", KEY_BLOB)
OTHER_LINE, OTHER_FP = _known_hosts("198.51.100.7", b"another-fake-host-key-0002")


def _env(tmp_path: Path, *, line: str = KNOWN_LINE, fingerprint: str = FINGERPRINT):
    key = tmp_path / "id_ed25519"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
    os.chmod(key, 0o600)
    hosts = tmp_path / "known_hosts"
    hosts.write_text(line + "\n", encoding="utf-8")
    target = InstallTarget(host="198.51.100.7", user="worker", workspace=WS, fingerprint=fingerprint, port=2222)
    return target, key, hosts


class FakeRemote:
    """Minimal shell simulator: enough of the generated scripts to prove real content/hashes."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.modes: dict[str, int] = {}
        self.calls: list[tuple[list[str], str | None]] = []
        self.systemctl: list[str] = []

    def runner(self, argv, *, input=None, stdout=None, stderr=None, text=False, timeout=None, check=False):
        self.calls.append((list(argv), input))
        command = argv[-1]
        if command == "-s":
            self._script(input)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if command.startswith("for c in"):
            return subprocess.CompletedProcess(argv, 0, stdout="sha256sum=yes\nmkdir=yes\nbase64=yes\npython3=yes\nsystemctl=yes\nworker_ready=yes\n", stderr="")
        if command.startswith(('test ! -e ', 'systemctl --user is-active')):
            return subprocess.CompletedProcess(argv, 0, stdout="yes", stderr="")
        if "sha256sum --" in command:
            tail = command.split("sha256sum --", 1)[1].split("2>/dev/null", 1)[0]
            lines = []
            for rel in shlex.split(tail):
                full = posixpath.join(WS, rel)
                if full in self.files:
                    digest = hashlib.sha256(self.files[full].encode("utf-8")).hexdigest()
                    lines.append(f"{digest}  {rel}")
            return subprocess.CompletedProcess(argv, 0, stdout="\n".join(lines), stderr="")
        if command.startswith("python3 -c "):
            path = shlex.split(command)[-1]
            return _receipt_read_process(argv, path, self.files)
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unknown command")

    def _script(self, script: str) -> None:
        pending: dict[str, tuple[str, int | None]] = {}
        for raw in script.splitlines():
            line = raw.strip()
            if not line or line in {"set -eu", "set -u", "umask 077", "fi"} or line.startswith('if [ "$(readlink '):
                continue
            match = re.match(r"printf '%s' (\S+) \| base64 -d > (.+)$", line)
            if match:
                decoded = base64.b64decode(match.group(1)).decode("utf-8")
                pending[shlex.split(match.group(2))[0]] = (decoded, None)
                continue
            match = re.match(r"chmod ([0-7]+) (.+)$", line)
            if match:
                dest = shlex.split(match.group(2))[0]
                content, _ = pending.get(dest, ("", None))
                pending[dest] = (content, int(match.group(1), 8))
                continue
            match = re.match(r"mv -f (.+) (.+)$", line)
            if match:
                src, dst = shlex.split(match.group(1))[0], shlex.split(match.group(2))[0]
                content, mode = pending.pop(src, ("", None))
                self.files[dst] = content
                if mode is not None:
                    self.modes[dst] = mode
                continue
            match = re.match(r"if \[ -f (.+) \]; then cp (.+) (.+); fi$", line)
            if match:
                backup, _, dst = (shlex.split(match.group(i))[0] for i in (1, 2, 3))
                if backup in self.files:
                    self.files[dst] = self.files[backup]
                continue
            match = re.match(r"stat -c %a (.+) > (.+)$", line)
            if match:
                continue
            tokens = shlex.split(line)
            if tokens[0] == "mkdir":
                continue
            if tokens[0] == "test":
                assert tokens[-1] in self.files
                continue
            if tokens[0] == "ln":
                self.files[tokens[-1]] = self.files[tokens[-2]]
                continue
            if tokens[0] == "systemctl":
                self.systemctl.append(" ".join(tokens[1:]))
                continue
            if tokens[0] == "cp" and len(tokens) >= 3:
                src, dst = tokens[-2:]
                self.files[dst] = self.files[src]
                if src in self.modes:
                    self.modes[dst] = self.modes[src]
                continue
            if tokens[0] == "rm" and len(tokens) >= 2:
                self.files.pop(tokens[-1], None)
                continue
            if tokens[0].startswith("systemctl"):
                self.systemctl.append(line)
                continue
            raise AssertionError(f"unhandled script line: {line}")

    def mutations(self) -> int:
        return sum(1 for argv, stdin in self.calls if argv[-1] == "-s" and stdin is not None)


def _installer(tmp_path: Path, remote: FakeRemote, **kwargs: object) -> SelfInstaller:
    env_kwargs = {k: kwargs.pop(k) for k in ("line", "fingerprint") if k in kwargs}
    target, key, hosts = _env(tmp_path, **env_kwargs)
    return SelfInstaller(target, runner=remote.runner, key_file=key, known_hosts_file=hosts, **kwargs)


def test_install_target_validates_inputs(tmp_path: Path):
    target, _, _ = _env(tmp_path)
    assert target.to_dict()["port"] == 2222
    with pytest.raises(SelfInstallError):
        InstallTarget(host="bad host!", user="worker", workspace=WS, fingerprint=FINGERPRINT)
    with pytest.raises(SelfInstallError):
        InstallTarget(host="198.51.100.7", user="worker", workspace="/etc", fingerprint=FINGERPRINT)
    with pytest.raises(SelfInstallError):
        InstallTarget(host="198.51.100.7", user="worker", workspace=WS, fingerprint="MD5:bad")


def test_cloud_key_guard_and_pinned_ssh():
    assert contains_cloud_key("sk-proj-abcdefghijklmnopqrstuvwx")
    assert not contains_cloud_key("model = local")
    with pytest.raises(SelfInstallError, match="cloud credential"):
        ManagedFile("skills/leak.md", "key = sk-abcdefghijklmnopqrstuvwx")


def test_ssh_argv_targets_pinned_destination(tmp_path: Path):
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    assert installer.ssh_argv[-1] == "worker@198.51.100.7"
    installer.preflight()
    argv = remote.calls[0][0]
    assert argv[-2] == "worker@198.51.100.7" and argv[-1].startswith("for c in")
    assert any(part.startswith("UserKnownHostsFile=") for part in argv)


def test_ssh_rejects_unpinned_fingerprint(tmp_path: Path):
    remote = FakeRemote()
    with pytest.raises(TransportError, match="fingerprint mismatch"):
        _installer(tmp_path, remote, line=OTHER_LINE, fingerprint=FINGERPRINT)
    assert not remote.calls


def test_preflight_and_plan_are_read_only(tmp_path: Path):
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    assert installer.preflight()["ok"] is True
    files = default_manifest(installer.target)
    preview = installer.apply(files, execute=False)
    assert preview["status"] == "preview" and len(preview["added"]) == len(files)
    flat = [token for argv, _ in remote.calls for token in argv]
    assert "StrictHostKeyChecking=yes" in flat and "BatchMode=yes" in flat
    assert remote.mutations() == 0
    assert any("-o" in argv and "BatchMode=yes" in argv for argv, _ in remote.calls)


def test_apply_is_idempotent_and_installs_real_files(tmp_path: Path):
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    files = default_manifest(installer.target)
    first = installer.apply(files, execute=True)
    assert first["status"] == "installed" and first["install_id"].startswith("inst-")
    for item in files:
        assert remote.files[posixpath.join(WS, item.relpath)] == item.content
    assert remote.modes[posixpath.join(WS, "bin/harness-worker")] == 0o755
    assert any("enable --now" in cmd for cmd in remote.systemctl)
    assert "[owner]" not in remote.files[posixpath.join(WS, "etc/worker.toml")]

    mutations_before = remote.mutations()
    second = installer.apply(files, execute=True)
    assert second["status"] == "unchanged" and second["added"] == [] and second["updated"] == []
    assert remote.mutations() == mutations_before

    check = installer.verify(first["install_id"])
    assert check["in_sync"] is True and check["drift"] == [] and check["mode"] == MODE_SELF_INSTALL


def test_verify_reports_drift(tmp_path: Path):
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    result = installer.apply(execute=True)
    remote.files[posixpath.join(WS, "etc/worker.toml")] = "drifted\n"
    check = installer.verify(result["install_id"])
    assert check["in_sync"] is False and check["drift"] == ["etc/worker.toml"]
    with pytest.raises(SelfInstallError, match="file changed after install"):
        installer.rollback(result["install_id"])
    assert remote.files[posixpath.join(WS, "etc/worker.toml")] == "drifted\n"


def test_rollback_restores_previous_content_and_is_idempotent(tmp_path: Path):
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    runtime_path = posixpath.join(WS, "etc/worker.toml")
    remote.files[runtime_path] = "# user-owned config\n"
    remote.modes[runtime_path] = 0o600
    skill = next(f for f in default_manifest(installer.target) if f.relpath.startswith("skills/"))
    skill_path = posixpath.join(WS, skill.relpath)
    remote.files[skill_path] = skill.content
    result = installer.apply(execute=True)
    assert remote.files[runtime_path] != "# user-owned config\n"

    rolled = installer.rollback(result["install_id"], execute=False)
    assert rolled["status"] == "preview" and "etc/worker.toml" in rolled["restored"]
    assert "bin/harness-worker" in rolled["removed"]
    assert remote.files[runtime_path] != "# user-owned config\n"

    rolled = installer.rollback(result["install_id"], execute=True)
    assert rolled["status"] == "rolled_back"
    assert remote.files[runtime_path] == "# user-owned config\n"
    assert remote.modes[runtime_path] == 0o600
    assert remote.files[skill_path] == skill.content
    assert posixpath.join(WS, "bin/harness-worker") not in remote.files
    assert posixpath.join(WS, "etc/harness-worker.service") not in remote.files
    assert any("disable --now" in cmd for cmd in remote.systemctl)
    assert installer.verify(result["install_id"])["status"] == "rolled_back"
    assert installer.rollback(result["install_id"], execute=True)["status"] == "already_rolled_back"


def test_apply_requires_working_systemd_before_writes(tmp_path: Path):
    class NoManager(FakeRemote):
        def runner(self, argv, **kwargs):
            result = super().runner(argv, **kwargs)
            result.stdout = result.stdout.replace("worker_ready=yes", "")
            return result

    remote = NoManager()
    with pytest.raises(SelfInstallError, match="systemd user manager"):
        _installer(tmp_path, remote).apply(execute=True)
    assert remote.mutations() == 0


def test_ssh_uses_only_validated_key(tmp_path: Path):
    class InspectPin(FakeRemote):
        def runner(self, argv, **kwargs):
            opt = next(part for part in argv if part.startswith("UserKnownHostsFile="))
            assert Path(opt.split("=", 1)[1]).read_text() == KNOWN_LINE + "\n"
            return super().runner(argv, **kwargs)

    _installer(tmp_path, InspectPin(), line=KNOWN_LINE + "\n" + OTHER_LINE).preflight()


def test_activation_failure_leaves_recoverable_receipt(tmp_path: Path):
    class BrokenActivation(FakeRemote):
        def runner(self, argv, **kwargs):
            if "systemctl --user enable --now" in (kwargs.get("input") or ""):
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="service start failed")
            return super().runner(argv, **kwargs)

    remote = BrokenActivation()
    installer = _installer(tmp_path, remote)
    planned = installer.apply()
    install_id = planned["install_id"]
    with pytest.raises(SelfInstallError, match=f"recovery ID {install_id}"):
        installer.apply(execute=True)
    assert installer.verify(install_id)["status"] == "pending"
    rolled = installer.rollback(install_id)
    assert rolled["status"] == "rolled_back"
    assert sorted(rolled["removed"]) == sorted(planned["added"])


def test_build_plan_is_pure(tmp_path: Path):
    target, _, _ = _env(tmp_path)
    files = default_manifest(target)
    remote = {item.relpath: item.sha256 for item in files[:-1]}
    plan = build_plan(target, files, remote)
    assert plan.added == (files[-1].relpath,) or plan.updated == (files[-1].relpath,)
    assert plan.install_id.startswith("inst-")


def test_self_install_cli_plan_apply_rollback_json(tmp_path: Path, capsys):
    target, key, hosts = _env(tmp_path)
    remote = FakeRemote()
    common = ["--host", target.host, "--user", target.user, "--workspace", WS,
              "--fingerprint", target.fingerprint, "--port", "2222",
              "--key-file", str(key), "--known-hosts", str(hosts), "--json"]

    assert main(["self-install", "plan", *common], runner=remote.runner) == 0
    planned = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert planned["mode"] == MODE_SELF_INSTALL and planned["status"] == "preview"

    assert main(["self-install", "apply", *common], runner=remote.runner) == 0
    applied = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert applied["status"] == "installed"
    install_id = applied["install_id"]

    assert main(["self-install", "verify", *common, "--install-id", install_id], runner=remote.runner) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["in_sync"] is True

    assert main(["self-install", "rollback", *common, "--install-id", install_id], runner=remote.runner) == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["status"] == "rolled_back"


def test_self_install_cli_rejects_bad_key_permissions(tmp_path: Path):
    target, key, hosts = _env(tmp_path)
    os.chmod(key, 0o644)
    rc = main(["self-install", "plan", "--host", target.host, "--workspace", WS,
               "--fingerprint", target.fingerprint, "--key-file", str(key), "--known-hosts", str(hosts)])
    assert rc == 2


def _receipt_doc(installer: SelfInstaller, install_id: str) -> dict:
    return {
        "schema": "harness.self-install.v2",
        "install_id": install_id,
        "status": "active",
        "mode": MODE_SELF_INSTALL,
        "target": installer.target.to_dict(),
        "created_at": 0,
        "files": {"etc/worker.toml": "a" * 64},
        "previous": {},
        "daemon": {"enabled": True, "unit": "harness-worker.service"},
    }


def _receipt_path(install_id: str) -> str:
    return posixpath.join(WS, ".harness-install", f"{install_id}.json")


def test_verify_and_rollback_reject_target_mismatch_before_remote_queries(tmp_path: Path):
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    result = installer.apply(execute=True)
    install_id = result["install_id"]
    assert installer.verify(install_id)["in_sync"] is True
    path = _receipt_path(install_id)
    receipt = json.loads(remote.files[path])

    for key, value in (("host", "198.51.100.8"), ("port", float(installer.target.port))):
        changed = json.loads(json.dumps(receipt))
        changed["target"][key] = value
        remote.files[path] = json.dumps(changed)
        calls_before = len(remote.calls)
        with pytest.raises(SelfInstallError, match="does not match the target"):
            installer.verify(install_id)
        assert len(remote.calls) == calls_before + 1
        with pytest.raises(SelfInstallError, match="does not match the target"):
            installer.rollback(install_id, execute=False)
        assert len(remote.calls) == calls_before + 2

    remote.files[path] = json.dumps(receipt)
    assert installer.verify(install_id)["in_sync"] is True


def test_receipt_rejects_malformed_files_previous_and_target(tmp_path: Path):
    cases = [
        ("files-list", lambda r: r.update(files=["etc/worker.toml"])),
        ("files-none", lambda r: r.update(files=None)),
        ("files-missing", lambda r: r.pop("files", None)),
        ("files-bad-path", lambda r: r.update(files={"../escape": "a" * 64})),
        ("files-bad-digest", lambda r: r.update(files={"etc/worker.toml": ["not-a-digest"]})),
        ("files-short-digest", lambda r: r.update(files={"etc/worker.toml": "abc"})),
        ("previous-list", lambda r: r.update(previous=["etc/worker.toml"])),
        ("previous-none", lambda r: r.update(previous=None)),
        ("previous-missing", lambda r: r.pop("previous", None)),
        ("previous-bad-entry", lambda r: r.update(previous={"etc/worker.toml": "a" * 64})),
        ("previous-missing-sha", lambda r: r.update(previous={"etc/worker.toml": {"mode": None}})),
        ("previous-bad-sha", lambda r: r.update(previous={"etc/worker.toml": {"sha256": 12}})),
        ("previous-unknown-file", lambda r: r.update(previous={"other/file": None})),
        ("install-id-mismatch", lambda r: r.update(install_id="inst-000000000000")),
        ("target-list", lambda r: r.update(target=[])),
        ("target-missing", lambda r: r.pop("target", None)),
        ("target-extra-key", lambda r: r["target"].update(extra="field")),
    ]
    for _name, mutate in cases:
        remote = FakeRemote()
        installer = _installer(tmp_path, remote)
        install_id = "inst-0123456789ab"
        receipt = _receipt_doc(installer, install_id)
        mutate(receipt)
        remote.files[_receipt_path(install_id)] = json.dumps(receipt)
        mutations_before = remote.mutations()
        with pytest.raises(SelfInstallError, match="receipt"):
            installer.verify(install_id)
        with pytest.raises(SelfInstallError, match="receipt"):
            installer.rollback(install_id, execute=True)
        assert remote.mutations() == mutations_before
        assert len(remote.calls) == 2


def test_legacy_v1_receipt_rolls_back_with_existing_shape(tmp_path: Path):
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    install_id = "inst-0123456789ab"
    rel = "etc/worker.toml"
    old_content, new_content = "old\n", "new\n"
    remote.files[posixpath.join(WS, rel)] = new_content
    backup = posixpath.join(WS, ".harness-install", "backups", install_id, rel.replace("/", "__"))
    remote.files[backup] = old_content
    receipt = {
        "schema": "harness.self-install.v1",
        "install_id": install_id,
        "status": "active",
        "mode": MODE_SELF_INSTALL,
        "target": installer.target.to_dict(),
        "files": {rel: hashlib.sha256(new_content.encode()).hexdigest()},
        "previous": {rel: {"sha256": hashlib.sha256(old_content.encode()).hexdigest(), "mode": None}},
        "unit_added": False,
    }
    remote.files[_receipt_path(install_id)] = json.dumps(receipt)
    rolled = installer.rollback(install_id, execute=True)
    assert rolled["status"] == "rolled_back" and rolled["restored"] == [rel]
    assert remote.files[posixpath.join(WS, rel)] == old_content


def test_receipt_errors_do_not_echo_remote_values_and_cli_returns_typed_error(tmp_path: Path, capsys):
    from sqwidix.exit_codes import EXIT_UNAVAILABLE

    secret = "sk-proj-" + "abcdefghijklmnopqrstuvwx"
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    install_id = "inst-0123456789ab"
    receipt = _receipt_doc(installer, install_id)
    receipt["files"] = {secret: secret}
    remote.files[_receipt_path(install_id)] = json.dumps(receipt)
    with pytest.raises(SelfInstallError) as excinfo:
        installer.verify(install_id)
    assert secret not in str(excinfo.value)

    target, key, hosts = _env(tmp_path)
    common = ["--host", target.host, "--user", target.user, "--workspace", WS,
              "--fingerprint", target.fingerprint, "--port", "2222",
              "--key-file", str(key), "--known-hosts", str(hosts), "--json"]
    rc = main(["self-install", "verify", *common, "--install-id", install_id], runner=remote.runner)
    captured = capsys.readouterr()
    assert rc == EXIT_UNAVAILABLE
    assert "invalid files section" in captured.err
    assert secret not in captured.out and secret not in captured.err
    assert "Traceback" not in captured.err and "AttributeError" not in captured.err


def _probe_secret() -> str:
    return "sk-" + "abcdefghijklmnop123456"


def _legacy_receipt_doc(installer: SelfInstaller, install_id: str, *, unit_added: bool | None = False) -> dict:
    rel = "etc/worker.toml"
    receipt = {
        "schema": "harness.self-install.v1",
        "install_id": install_id,
        "status": "active",
        "mode": MODE_SELF_INSTALL,
        "target": installer.target.to_dict(),
        "files": {rel: hashlib.sha256(b"new\n").hexdigest()},
        "previous": {rel: {"sha256": hashlib.sha256(b"old\n").hexdigest(), "mode": None}},
    }
    if unit_added is not None:
        receipt["unit_added"] = unit_added
    return receipt


def test_receipt_strict_top_level_shapes_and_transitional_v2(tmp_path: Path):
    secret = _probe_secret()
    invalid = [
        ("status-secret", lambda r: r.update(status=secret)),
        ("status-list", lambda r: r.update(status=["active"])),
        ("status-unknown", lambda r: r.update(status="installed")),
        ("schema-int", lambda r: r.update(schema=7)),
        ("schema-unknown", lambda r: r.update(schema="harness.self-install.v3")),
        ("mode-wrong", lambda r: r.update(mode="self-install")),
        ("mode-list", lambda r: r.update(mode=[MODE_SELF_INSTALL])),
        ("unknown-top", lambda r: r.update(extra={"secret": secret})),
        ("missing-daemon", lambda r: r.pop("daemon", None)),
        ("created-bool", lambda r: r.update(created_at=True)),
        ("created-str", lambda r: r.update(created_at=str(secret))),
        ("created-negative", lambda r: r.update(created_at=-1)),
        ("created-nan", lambda r: r.update(created_at=float("nan"))),
        ("created-inf", lambda r: r.update(created_at=float("inf"))),
        ("rolled-on-active", lambda r: r.update(rolled_back_at=1.0)),
        ("rolled-bad-time", lambda r: r.update(status="rolled_back", rolled_back_at="now")),
    ]
    for _name, mutate in invalid:
        remote = FakeRemote()
        installer = _installer(tmp_path, remote)
        install_id = "inst-0123456789ab"
        receipt = _receipt_doc(installer, install_id)
        mutate(receipt)
        remote.files[_receipt_path(install_id)] = json.dumps(receipt)
        with pytest.raises(SelfInstallError, match="receipt") as excinfo:
            installer.verify(install_id)
        assert secret not in str(excinfo.value)
        with pytest.raises(SelfInstallError, match="receipt"):
            installer.rollback(install_id, execute=True)
        assert remote.mutations() == 0
        assert len(remote.calls) == 2

    for status, extra in (("pending", {}), ("active", {}), ("rolled_back", {"rolled_back_at": 2.0})):
        remote = FakeRemote()
        installer = _installer(tmp_path, remote)
        install_id = "inst-0123456789ab"
        receipt = _receipt_doc(installer, install_id)
        receipt["status"] = status
        receipt.update(extra)
        remote.files[_receipt_path(install_id)] = json.dumps(receipt)
        check = installer.verify(install_id)
        assert check["status"] == status and check["in_sync"] is False
        if status == "rolled_back":
            assert installer.rollback(install_id, execute=False)["status"] == "already_rolled_back"


def test_receipt_strict_sections_reject_secret_and_malformed_values(tmp_path: Path):
    secret = _probe_secret()
    assert contains_cloud_key(secret)
    invalid = [
        ("daemon-secret-unit", lambda r: r.update(daemon={"enabled": True, "unit": secret})),
        ("daemon-secret-string", lambda r: r.update(daemon=secret)),
        ("daemon-enabled-int", lambda r: r.update(daemon={"enabled": 1, "unit": "harness-worker.service"})),
        ("daemon-enabled-str", lambda r: r.update(daemon={"enabled": "true", "unit": "harness-worker.service"})),
        ("daemon-extra-key", lambda r: r["daemon"].update(extra=secret)),
        ("daemon-missing-unit", lambda r: r["daemon"].pop("unit", None)),
        ("files-empty", lambda r: r.update(files={}, previous={})),
        ("files-secret-path", lambda r: r.update(files={secret: "a" * 64}, previous={})),
        ("files-nested-secret-path", lambda r: r.update(files={"skills/" + secret + ".md": "a" * 64}, previous={})),
        ("files-bool-digest", lambda r: r.update(files={"etc/worker.toml": True}, previous={})),
        ("previous-extra-key", lambda r: r.update(previous={"etc/worker.toml": {"sha256": "a" * 64, "mode": None, "x": 1}})),
        ("previous-mode-str", lambda r: r.update(previous={"etc/worker.toml": {"sha256": "a" * 64, "mode": "600"}})),
        ("previous-mode-int", lambda r: r.update(previous={"etc/worker.toml": {"sha256": "a" * 64, "mode": 0o600}})),
        ("previous-missing-mode", lambda r: r.update(previous={"etc/worker.toml": {"sha256": "a" * 64}})),
        ("previous-secret-rel", lambda r: r.update(previous={secret: None})),
    ]
    for _name, mutate in invalid:
        remote = FakeRemote()
        installer = _installer(tmp_path, remote)
        install_id = "inst-0123456789ab"
        receipt = _receipt_doc(installer, install_id)
        mutate(receipt)
        remote.files[_receipt_path(install_id)] = json.dumps(receipt)
        with pytest.raises(SelfInstallError, match="receipt") as excinfo:
            installer.verify(install_id)
        assert secret not in str(excinfo.value)
        with pytest.raises(SelfInstallError, match="receipt"):
            installer.rollback(install_id, execute=False)
        assert remote.mutations() == 0


def test_legacy_v1_receipts_preserve_bool_states_and_reject_malformed(tmp_path: Path):
    secret = _probe_secret()
    invalid = [
        ("unit-added-str", lambda r: r.update(unit_added="false")),
        ("unit-added-int", lambda r: r.update(unit_added=1)),
        ("v1-unknown-key", lambda r: r.update(extra=secret)),
        ("v1-daemon-key", lambda r: r.update(daemon={"enabled": True, "unit": "harness-worker.service"})),
        ("v1-created-bad", lambda r: r.update(created_at="now")),
        ("v1-mode-bad", lambda r: r.update(mode="self-install")),
    ]
    for _name, mutate in invalid:
        remote = FakeRemote()
        installer = _installer(tmp_path, remote)
        install_id = "inst-0123456789ab"
        receipt = _legacy_receipt_doc(installer, install_id)
        mutate(receipt)
        remote.files[_receipt_path(install_id)] = json.dumps(receipt)
        with pytest.raises(SelfInstallError, match="receipt") as excinfo:
            installer.verify(install_id)
        assert secret not in str(excinfo.value)
        with pytest.raises(SelfInstallError, match="receipt"):
            installer.rollback(install_id, execute=True)
        assert remote.mutations() == 0

    rel = "etc/worker.toml"
    for unit_added, expect_disable in ((None, False), (False, False), (True, True)):
        remote = FakeRemote()
        installer = _installer(tmp_path, remote)
        install_id = "inst-0123456789ab"
        receipt = _legacy_receipt_doc(installer, install_id, unit_added=unit_added)
        remote.files[posixpath.join(WS, rel)] = "new\n"
        backup = posixpath.join(WS, ".harness-install", "backups", install_id, rel.replace("/", "__"))
        remote.files[backup] = "old\n"
        remote.files[_receipt_path(install_id)] = json.dumps(receipt)
        rolled = installer.rollback(install_id, execute=True)
        assert rolled["status"] == "rolled_back" and rolled["restored"] == [rel]
        assert remote.files[posixpath.join(WS, rel)] == "old\n"
        assert any("disable --now" in cmd for cmd in remote.systemctl) is expect_disable
        assert installer.verify(install_id)["status"] == "rolled_back"


def test_receipt_secret_fields_and_remote_errors_do_not_echo(tmp_path: Path, capsys):
    from sqwidix.exit_codes import EXIT_UNAVAILABLE

    secret = _probe_secret()
    target, key, hosts = _env(tmp_path)
    common = ["--host", target.host, "--user", target.user, "--workspace", WS,
              "--fingerprint", target.fingerprint, "--port", "2222",
              "--key-file", str(key), "--known-hosts", str(hosts)]
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    result = installer.apply(execute=True)
    install_id = result["install_id"]
    path = _receipt_path(install_id)
    baseline = json.loads(remote.files[path])
    mutations = [
        ("status", lambda r: r.update(status=secret)),
        ("daemon", lambda r: r.update(daemon={"enabled": True, "unit": secret})),
        ("path", lambda r: r.update(files={secret: "a" * 64}, previous={})),
    ]
    for label, mutate in mutations:
        receipt = json.loads(json.dumps(baseline))
        mutate(receipt)
        remote.files[path] = json.dumps(receipt)
        with pytest.raises(SelfInstallError) as excinfo:
            if label == "daemon":
                installer.apply(execute=False)
            else:
                installer.verify(install_id)
        assert secret not in str(excinfo.value)
        capsys.readouterr()
        rc = main(["self-install", "verify", *common, "--install-id", install_id], runner=remote.runner)
        captured = capsys.readouterr()
        assert rc == EXIT_UNAVAILABLE
        assert secret not in captured.out and secret not in captured.err
        assert "receipt" in captured.err and "Traceback" not in captured.err
        rc = main(["self-install", "apply", *common, "--json"], runner=remote.runner)
        captured = capsys.readouterr()
        assert rc == EXIT_UNAVAILABLE
        assert secret not in captured.out and secret not in captured.err

    class SecretRemote(FakeRemote):
        def __init__(self, mode: str) -> None:
            super().__init__()
            self.mode = mode

        def runner(self, argv, **kwargs):
            if argv[-1].startswith("python3 -c "):
                if self.mode == "exit":
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"remote failed {secret}")
                return subprocess.CompletedProcess(
                    argv, 0, stdout="harness-receipt:present\n" + '{"broken": "' + secret, stderr=""
                )
            return super().runner(argv, **kwargs)

    for mode in ("exit", "json"):
        rc = main(["self-install", "verify", *common, "--install-id", "inst-0123456789ab"],
                  runner=SecretRemote(mode).runner)
        captured = capsys.readouterr()
        assert rc == EXIT_UNAVAILABLE
        assert secret not in captured.out and secret not in captured.err
        assert "Traceback" not in captured.err


def _receipt_read_process(argv, path: str, files: dict[str, str]):
    if path not in files:
        return subprocess.CompletedProcess(argv, 0, stdout="harness-receipt:absent\n", stderr="")
    return subprocess.CompletedProcess(
        argv, 0, stdout="harness-receipt:present\n" + files[path], stderr=""
    )


def test_receipt_absent_empty_and_safe_install_ids(tmp_path: Path):
    remote = FakeRemote()
    installer = _installer(tmp_path, remote)
    install_id = "inst-0123456789ab"
    with pytest.raises(SelfInstallError, match="install receipt not found"):
        installer.verify(install_id)
    with pytest.raises(SelfInstallError, match="install receipt not found"):
        installer.rollback(install_id, execute=True)
    assert remote.mutations() == 0 and len(remote.calls) == 2

    files = (ManagedFile("etc/worker.toml", "runtime\n"),)
    preview = installer.apply(files, execute=False)
    assert preview["status"] == "preview" and remote.mutations() == 0
    installed = installer.apply(files, execute=True)
    assert installed["status"] == "installed"
    assert installer.verify(installed["install_id"])["in_sync"] is True
    assert installer.apply(files, execute=True)["status"] == "unchanged"

    calls = len(remote.calls)
    for bad in ("../escape", "inst-0123456789AB", "inst-0123456789abc", "inst-0123456789a/", ""):
        with pytest.raises(SelfInstallError, match="invalid install ID"):
            installer.verify(bad)
        with pytest.raises(SelfInstallError, match="invalid install ID"):
            installer.rollback(bad, execute=True)
        assert len(remote.calls) == calls


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode", "match"),
    [
        ("harness-receipt:present\n", "", 0, "install receipt is empty"),
        ("harness-receipt:present\n \n\t", "", 0, "install receipt is empty"),
        ("harness-receipt:present\nnull", "", 0, "unexpected shape"),
        ("harness-receipt:present\n[\"not-a-receipt\"]", "", 0, "unexpected shape"),
        ("", "", 0, "unexpected response"),
        ("unknown\n", "", 0, "unexpected response"),
        ("", "install receipt is unreadable", 4, "install receipt is unreadable"),
        ("", "install receipt is not a regular file", 3, "not a regular file"),
        ("harness-receipt:present\n", "cat: simulated read failure", 1, "remote call exited 1"),
        ("", "cat: simulated read failure", 1, "remote call exited 1"),
    ],
    ids=["empty", "whitespace", "null-json", "list-json", "no-response", "unexpected-response",
         "unreadable", "not-regular", "exit-after-marker", "exit-empty"],
)
def test_receipt_read_failures_fail_closed_and_keep_apply_guard(
    tmp_path: Path, stdout: str, stderr: str, returncode: int, match: str
):
    class FailingReceiptRemote(FakeRemote):
        def runner(self, argv, **kwargs):
            if argv[-1].startswith("python3 -c "):
                return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)
            return super().runner(argv, **kwargs)

    remote = FailingReceiptRemote()
    installer = _installer(tmp_path, remote)
    install_id = "inst-0123456789ab"
    files = (ManagedFile("etc/worker.toml", "runtime\n"),)
    with pytest.raises(SelfInstallError, match=match):
        installer.verify(install_id)
    with pytest.raises(SelfInstallError, match=match):
        installer.rollback(install_id, execute=True)
    assert remote.mutations() == 0

    plan = build_plan(installer.target, files, {})
    remote.files[_receipt_path(plan.install_id)] = json.dumps(_receipt_doc(installer, plan.install_id))
    mutations_before = remote.mutations()
    with pytest.raises(SelfInstallError, match=match):
        installer.apply(files, execute=True)
    assert remote.mutations() == mutations_before


def test_receipt_read_shell_distinguishes_absent_empty_and_wrong_type(tmp_path: Path):
    class LocalShellReceiptRemote(FakeRemote):
        def runner(self, argv, **kwargs):
            command = argv[-1]
            if command.startswith("python3 -c "):
                proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False)
                return subprocess.CompletedProcess(argv, proc.returncode, proc.stdout, proc.stderr)
            return super().runner(argv, **kwargs)

    remote = LocalShellReceiptRemote()
    _, key, hosts = _env(tmp_path)
    workspace = tmp_path / "worker"
    target = InstallTarget(host="198.51.100.7", user="worker", workspace=str(workspace),
                           fingerprint=FINGERPRINT, port=2222)
    installer = SelfInstaller(target, runner=remote.runner, key_file=key, known_hosts_file=hosts)
    install_id = "inst-0123456789ab"
    path = workspace / ".harness-install" / f"{install_id}.json"

    with pytest.raises(SelfInstallError, match="install receipt not found"):
        installer.verify(install_id)

    path.parent.mkdir(parents=True)
    path.write_text("", encoding="utf-8")
    with pytest.raises(SelfInstallError, match="install receipt is empty"):
        installer.verify(install_id)

    path.write_text(" \n\t\n", encoding="utf-8")
    with pytest.raises(SelfInstallError, match="install receipt is empty"):
        installer.verify(install_id)

    path.write_text(json.dumps(_receipt_doc(installer, install_id)), encoding="utf-8")
    check = installer.verify(install_id)
    assert check["status"] == "active" and check["in_sync"] is False
    assert check["drift"] == ["etc/worker.toml"]

    if os.geteuid() != 0:
        path.chmod(0o000)
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.verify(install_id)
        path.chmod(0o600)

    path.unlink()
    path.mkdir()
    with pytest.raises(SelfInstallError, match="not a regular file"):
        installer.verify(install_id)
    path.rmdir()
    path.symlink_to(workspace / "receipt-target.json")
    with pytest.raises(SelfInstallError, match="not a regular file"):
        installer.verify(install_id)
    path.unlink()
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(SelfInstallError, match="not valid JSON"):
        installer.verify(install_id)
    assert remote.mutations() == 0


def _local_shell_remote() -> FakeRemote:
    class LocalShellRemote(FakeRemote):
        def runner(self, argv, **kwargs):
            if argv[-1].startswith(("python3 -c ", "if [ ! -e ")):
                proc = subprocess.run(["sh", "-c", argv[-1]], capture_output=True, text=True, check=False)
                return subprocess.CompletedProcess(argv, proc.returncode, proc.stdout, proc.stderr)
            return super().runner(argv, **kwargs)

    return LocalShellRemote()


def _local_workspace_installer(tmp_path: Path, remote: FakeRemote) -> tuple[SelfInstaller, Path]:
    _, key, hosts = _env(tmp_path)
    workspace = tmp_path / "worker"
    target = InstallTarget(host="198.51.100.7", user="worker", workspace=str(workspace),
                           fingerprint=FINGERPRINT, port=2222)
    return SelfInstaller(target, runner=remote.runner, key_file=key, known_hosts_file=hosts), workspace


@pytest.mark.skipif(os.geteuid() == 0, reason="requires non-root permission enforcement")
def test_receipt_unsearchable_parent_fails_closed_without_mutations(tmp_path: Path):
    remote = _local_shell_remote()
    installer, workspace = _local_workspace_installer(tmp_path, remote)
    files = (ManagedFile("etc/worker.toml", "runtime\n"),)
    install_id = "inst-0123456789ab"
    plan = build_plan(installer.target, files, {})
    receipt_dir = workspace / ".harness-install"
    receipt_dir.mkdir(parents=True)
    receipt = receipt_dir / f"{install_id}.json"
    receipt.write_text(json.dumps(_receipt_doc(installer, install_id)), encoding="utf-8")

    receipt_dir.chmod(0o000)
    try:
        mutations_before = remote.mutations()
        for action in (
            lambda: installer.verify(install_id),
            lambda: installer.rollback(install_id, execute=True),
            lambda: installer.apply(files, execute=False),
            lambda: installer.apply(files, execute=True),
        ):
            with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
                action()
        assert remote.mutations() == mutations_before == 0
    finally:
        receipt_dir.chmod(0o700)

    receipt.chmod(0o000)
    try:
        mutations_before = remote.mutations()
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.verify(install_id)
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.rollback(install_id, execute=True)
        assert remote.mutations() == mutations_before
    finally:
        receipt.chmod(0o600)

    plan_receipt = receipt_dir / f"{plan.install_id}.json"
    plan_receipt.write_text(json.dumps(_receipt_doc(installer, plan.install_id)), encoding="utf-8")
    plan_receipt.chmod(0o000)
    try:
        mutations_before = remote.mutations()
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.apply(files, execute=False)
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.apply(files, execute=True)
        assert remote.mutations() == mutations_before
    finally:
        plan_receipt.chmod(0o600)

    mutations_before = remote.mutations()
    with pytest.raises(SelfInstallError, match="is incomplete or changed"):
        installer.apply(files, execute=True)
    assert remote.mutations() == mutations_before
    check = installer.verify(plan.install_id)
    assert check["status"] == "active" and check["drift"] == ["etc/worker.toml"]


@pytest.mark.skipif(os.geteuid() == 0, reason="requires non-root permission enforcement")
def test_receipt_stat_path_errors_fail_closed(tmp_path: Path):
    remote = _local_shell_remote()
    installer, workspace = _local_workspace_installer(tmp_path, remote)
    files = (ManagedFile("etc/worker.toml", "runtime\n"),)
    install_id = "inst-0123456789ab"
    receipt_dir = workspace / ".harness-install"

    workspace.mkdir(parents=True)
    receipt_dir.mkdir()
    receipt = receipt_dir / f"{install_id}.json"
    receipt.write_text(json.dumps(_receipt_doc(installer, install_id)), encoding="utf-8")
    workspace.chmod(0o000)
    try:
        mutations_before = remote.mutations()
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.verify(install_id)
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.apply(files, execute=True)
        assert remote.mutations() == mutations_before
    finally:
        workspace.chmod(0o700)
    receipt.unlink()
    receipt_dir.rmdir()
    workspace.rmdir()

    workspace.mkdir()
    receipt_dir.write_text("not a directory\n", encoding="utf-8")
    try:
        mutations_before = remote.mutations()
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.verify(install_id)
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.apply(files, execute=True)
        assert remote.mutations() == mutations_before
    finally:
        receipt_dir.unlink()
        workspace.rmdir()

    workspace.mkdir()
    receipt_dir.symlink_to(workspace / "missing-target")
    try:
        mutations_before = remote.mutations()
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.verify(install_id)
        with pytest.raises(SelfInstallError, match="install receipt is unreadable"):
            installer.apply(files, execute=True)
        assert remote.mutations() == mutations_before
    finally:
        receipt_dir.unlink()
        workspace.rmdir()
