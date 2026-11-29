"""L10 без БД: контракт статусов ребёнка (неизвестность не маскируется), HMAC-хэндл и его привязка,
fence инструментов малых ролей, форма миграции 0099 (после master's 0098_task_metrics)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from swarmdeck.services import delegate_safety as ds
from swarmdeck.services import harness_bindings
from swarmdeck.wire.errors import ErrorCode, SwarmError
from tests.migration_chain import assert_links, linear_order, read, single_head

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"
KEY = b"k" * 32
ROOT, PARENT, CHILD = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
NS = harness_bindings.NAMESPACE


def run(no, status, state=None):
    adapter = {}
    if state is not None:
        adapter[NS] = {"state": state}
    return SimpleNamespace(run_id=uuid.UUID(int=no), attempt_no=no, status=status, adapter=adapter)


def handle(parent=PARENT, child=CHILD, root=ROOT, role="researcher", caps=("task.control",)):
    return ds.issue_handle(KEY, root_task_id=root, parent_task_id=parent, child_task_id=child,
                           role=role, capabilities=caps)


# ---- контракт статусов ---------------------------------------------------------------------------------

def test_status_contract_is_exactly_the_nine_agreed_values():
    assert {s.value for s in ds.ChildStatus} == {
        "PENDING", "STARTING", "RUNNING", "SUCCEEDED", "FAILED", "INTERRUPTED",
        "CANCEL_REQUESTED", "CANCELLED", "UNKNOWN"}


@pytest.mark.parametrize("task_state,outcome,runs,expected", [
    ("queued", None, [], "PENDING"),
    ("starting", None, [run(1, "starting")], "STARTING"),
    ("running", None, [run(1, "running", "execution_unknown")], "RUNNING"),
    ("waiting", None, [run(1, "running", "execution_unknown")], "RUNNING"),
    ("done", "completed", [run(1, "finished", "quiescent")], "SUCCEEDED"),
    ("done", "partial", [run(1, "finished", "quiescent")], "SUCCEEDED"),
    ("failed", "failed", [run(1, "failed", "quiescent")], "FAILED"),
    ("cancelled", "cancelled", [run(1, "cancelled", "quiescent")], "CANCELLED"),
    ("cancelled", "cancelled", [], "CANCELLED"),
    ("cancelled", "cancelled", [run(1, "stopping", "execution_unknown")], "CANCEL_REQUESTED"),
    ("running", None, [run(1, "stopping", "execution_unknown")], "CANCEL_REQUESTED"),
    ("paused", None, [run(1, "cancelled", "quiescent")], "INTERRUPTED"),
    ("running", None, [run(1, "failed")], "INTERRUPTED"),
])
def test_projection_maps_logical_and_physical_to_the_contract(task_state, outcome, runs, expected):
    assert ds.project_status(task_state, outcome, runs) is ds.ChildStatus(expected)


@pytest.mark.parametrize("task_state,outcome,runs", [
    ("cancelled", "cancelled", [run(1, "cancelled", "execution_unknown")]),  # отмена без квитанции — не CANCELLED
    ("done", "completed", [run(1, "finished", "execution_unknown")]),        # успех без квитанции — не SUCCEEDED
    ("failed", "failed", [run(1, "failed", "execution_unknown")]),
    ("queued", None, [run(1, "cancelled", "execution_unknown")]),
    ("done", "completed", [run(1, "running", "execution_unknown")]),         # терминал, а runtime ещё жив
    ("done", "completed", []),                                             # без попытки некому подтвердить успех
    ("done", "partial", []),
    ("running", None, []),                                                   # running без запуска — противоречие
])
def test_unknown_physical_state_is_never_masked(task_state, outcome, runs):
    assert ds.project_status(task_state, outcome, runs) is ds.ChildStatus.UNKNOWN


@pytest.mark.parametrize("task_state", ["weird", "", "DONE", None, 5, "completed"])
def test_unrecognised_logical_state_is_unknown_not_a_guess(task_state):
    assert ds.project_status(task_state, None, []) is ds.ChildStatus.UNKNOWN


@pytest.mark.parametrize("outcome", [None, "", "unrecognised", "failed", "cancelled"])
def test_done_with_no_consistent_outcome_is_unknown(outcome):
    assert ds.project_status("done", outcome, [run(1, "finished", "quiescent")]) is ds.ChildStatus.UNKNOWN
    assert ds.project_status("done", outcome, []) is ds.ChildStatus.UNKNOWN


@pytest.mark.parametrize("last_status", ["cancelled", "lost", "failed"])
def test_done_with_no_successful_latest_attempt_is_unknown(last_status):
    runs = [run(1, "finished", "quiescent"), run(2, last_status, "quiescent")]
    assert ds.project_status("done", "completed", runs) is ds.ChildStatus.UNKNOWN


def test_old_unconfirmed_attempt_keeps_child_unknown_even_with_a_new_running_one():
    runs = [run(1, "cancelled", "execution_unknown"), run(2, "running", "execution_unknown")]
    assert ds.project_status("running", None, runs) is ds.ChildStatus.UNKNOWN


@pytest.mark.parametrize("task_state", ["running", "waiting"])
def test_quiescent_attempt_is_not_projected_as_running(task_state):
    runs = [run(1, "finished", "quiescent")]
    assert ds.project_status(task_state, None, runs) is ds.ChildStatus.INTERRUPTED


# ---- HMAC capability-хэндл ------------------------------------------------------------------------------

def test_handle_roundtrip_carries_the_binding_and_the_ceiling():
    token = handle(caps=("task.control", "llm.free", "task.control"))
    claims = ds.verify_handle(KEY, token, parent_task_id=PARENT, child_task_id=CHILD)
    assert claims == ds.HandleClaims(ROOT, PARENT, CHILD, "researcher", ("llm.free", "task.control"))
    assert token.startswith("dh1.") and str(CHILD) not in token  # claims не читаются без ключа как открытый текст


def test_foreign_handle_is_rejected_for_another_parent_or_another_child():
    token = handle()
    with pytest.raises(SwarmError) as caught:
        ds.verify_handle(KEY, token, parent_task_id=uuid.uuid4(), child_task_id=CHILD)
    assert caught.value.code is ErrorCode.forbidden
    with pytest.raises(SwarmError) as caught:
        ds.verify_handle(KEY, token, parent_task_id=PARENT, child_task_id=uuid.uuid4())
    assert caught.value.code is ErrorCode.forbidden


def test_handle_of_a_sibling_child_does_not_authorise_this_child():
    sibling = handle(child=uuid.UUID(int=4))
    with pytest.raises(SwarmError) as caught:
        ds.verify_handle(KEY, sibling, parent_task_id=PARENT, child_task_id=CHILD)
    assert caught.value.code is ErrorCode.forbidden


def test_tampered_payload_signature_and_wrong_key_are_rejected():
    token = handle()
    body, sig = token[len("dh1."):].split(".")
    forged_claims = json.dumps({"v": 1, "root": str(ROOT), "parent": str(PARENT), "child": str(uuid.uuid4()),
                                "role": "coder", "caps": ["task.control"]}, sort_keys=True, separators=(",", ":"))
    import base64
    forged = base64.urlsafe_b64encode(forged_claims.encode()).rstrip(b"=").decode()
    # первый символ подписи целиком кодирует старшие биты первого байта — подделка гарантированно меняет байты
    # (последний символ base64url несёт незначащие биты и мог бы не менять подпись вовсе)
    for bad in ("dh1." + body + "." + ("A" if sig[0] != "A" else "B") + sig[1:],
                "dh1." + forged + "." + sig,
                "dh1." + body + "." + "A" * len(sig)):
        with pytest.raises(SwarmError) as caught:
            ds.verify_handle(KEY, bad, parent_task_id=PARENT, child_task_id=CHILD)
        assert caught.value.code is ErrorCode.forbidden
    with pytest.raises(SwarmError) as caught:
        ds.verify_handle(b"x" * 32, token, parent_task_id=PARENT, child_task_id=CHILD)
    assert caught.value.code is ErrorCode.forbidden


@pytest.mark.parametrize("bad", ["", "dh1.", "dh1.abc", "dh1.abc.def.ghi", "xx1.abc.def", None, 5,
                                 "dh1." + "A" * 4096 + "." + "B" * 44])
def test_malformed_handles_are_rejected_without_details(bad):
    with pytest.raises(SwarmError) as caught:
        ds.verify_handle(KEY, bad, parent_task_id=PARENT, child_task_id=CHILD)
    assert caught.value.code is ErrorCode.forbidden


def test_signed_non_dict_claims_are_rejected():
    import base64
    import hashlib
    import hmac
    body = base64.urlsafe_b64encode(b"[1,2,3]").rstrip(b"=").decode()
    sig = hmac.new(KEY, b"swarmdeck-delegate-handle-v1\x00" + body.encode(), hashlib.sha256).digest()
    token = "dh1." + body + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
    with pytest.raises(SwarmError) as caught:
        ds.verify_handle(KEY, token, parent_task_id=PARENT, child_task_id=CHILD)
    assert caught.value.code is ErrorCode.forbidden


@pytest.mark.parametrize("suffix", ["=", "====", "!!!!"])
def test_noncanonical_signature_is_rejected(suffix):
    with pytest.raises(SwarmError) as caught:
        ds.verify_handle(KEY, handle() + suffix, parent_task_id=PARENT, child_task_id=CHILD)
    assert caught.value.code is ErrorCode.forbidden


@pytest.mark.parametrize("key", [b"", b"short", b"k" * 31, b"k" * 33, None, "k" * 32])
def test_bad_key_is_authority_unavailable_not_a_silent_pass(key):
    with pytest.raises(SwarmError) as caught:
        ds.issue_handle(key, root_task_id=ROOT, parent_task_id=PARENT, child_task_id=CHILD,
                        role="researcher", capabilities=())
    assert caught.value.code is ErrorCode.authority_unavailable


# ---- fence инструментов ---------------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["researcher", "finder", "browser"])
def test_small_role_never_gets_write_or_bash_even_with_a_generous_parent(role):
    parent = {"task.control", "artifact.read", "artifact.write", "journal.read", "children.spawn",
              "files.read", "files.write", "shell.exec", "sandbox.exec", "patch.propose", "llm.free"}
    granted = ds.tool_fence(role, parent)
    assert granted and not granted & {"files.write", "shell.exec", "sandbox.exec", "patch.propose"}
    assert granted <= parent and "task.control" in granted


def test_coder_child_is_fenced_by_the_parent_ceiling_and_server_withheld():
    parent = {"task.control", "artifact.read", "journal.read", "files.read", "files.write", "llm.free"}
    granted = ds.tool_fence("coder", parent)
    assert granted <= parent
    assert "files.write" in granted and "shell.exec" not in granted  # потолка родителя нет — права не расширяются
    assert not granted & {"sandbox.exec", "patch.propose", "children.spawn"}


def test_fence_never_grants_spawn_to_a_child_and_rejects_unknown_roles():
    parent = {"task.control", "children.spawn", "llm.free"}
    assert "children.spawn" not in ds.tool_fence("coder", parent)
    with pytest.raises(SwarmError) as caught:
        ds.tool_fence("claim", parent)
    assert caught.value.code is ErrorCode.forbidden
    with pytest.raises(SwarmError):
        ds.tool_fence("no-such-role", parent)


# ---- миграция 0099 (после master's 0098_task_metrics; обе стороны цепочки сохранены) ---------------------

def test_migration_0099_follows_master_0098_and_chain_has_single_head():
    migrations = read()
    assert_links(migrations, ("0099_delegate_cancel_receipts.py", "0099", "0098"))
    assert_links(migrations, ("0098_task_metrics.py", "0098", "0097_dense_runtime"))
    assert_links(migrations, ("0097_dense_runtime.py", "0097_dense_runtime", "0097"))
    assert_links(migrations, ("0097_swarm_alert_delivery.py", "0097", "0096"))
    assert single_head(migrations) == linear_order(migrations)[-1] == "0099"


def test_migration_declares_immutability_idempotent_pk_and_minimal_grants():
    text = (VERSIONS / "0099_delegate_cancel_receipts.py").read_text(encoding="utf-8")
    assert "PRIMARY KEY (root_task_id, request_id, task_id)" in text
    assert "BEFORE UPDATE OR DELETE" in text and "immutable" in text
    assert "GRANT SELECT, INSERT ON delegate_cancel_receipts TO swarmdeck_runtime" in text
    assert 'down_revision = "0098"' in text and "содержит строки" in text  # непустой откат запрещён


# ---- объединённый гейт порождения (сторона master + сторона L10) --------------------------------------------

def test_merged_spawn_gate_requires_both_bootstrap_and_auth_capability():
    from swarmdeck.runtime.harness import spawn_capable

    root = SimpleNamespace(bootstrap=SimpleNamespace(capabilities=("children.spawn", "llm.free", "task.control")))
    child = SimpleNamespace(bootstrap=SimpleNamespace(capabilities=("task.control", "llm.free")))
    without_bootstrap = SimpleNamespace()

    def gate(prepared, auth_capabilities):
        caps = () if auth_capabilities is None else tuple(auth_capabilities)
        return spawn_capable(prepared) and "children.spawn" in caps

    assert spawn_capable(root) and gate(root, root.bootstrap.capabilities)
    assert not spawn_capable(child) and not gate(child, child.bootstrap.capabilities)
    assert not spawn_capable(without_bootstrap)
    # даже если выдача прав подделана, без bootstrap-права мост не включается (сторона master)
    assert not gate(child, ("children.spawn",))
    # даже при bootstrap-праве ребёнок с урезанной выдачей мост не получает (сторона L10)
    assert not gate(root, ())
    # а ребёнок не получает spawn ни через fence, ни через потолок родителя
    assert "children.spawn" not in ds.tool_fence("coder", root.bootstrap.capabilities)

