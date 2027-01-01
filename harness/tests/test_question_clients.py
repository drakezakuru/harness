"""P020: stale clients cannot publish a second durable owner decision."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from sqwidix.questions import QuestionError, QuestionStore


def answers(root: Path):
    return [json.loads(line) for line in (root / "questions.jsonl").read_text().splitlines()
            if json.loads(line).get("kind") == "answer"]


def test_empty_durable_queue_is_readable_before_the_session_exists(tmp_path):
    store = QuestionStore(tmp_path / "missing")
    assert store.pending() == []
    assert store.get("unknown") is None


def test_stale_cancel_cannot_erase_an_accepted_answer(tmp_path):
    root = tmp_path / "session"
    first = QuestionStore(root)
    question = first.ask(text="Continue?", step=1)
    stale = QuestionStore(root)
    first.answer(question.question_id, text="yes")
    stale.cancel(question.question_id)
    restored = QuestionStore(root)
    assert restored.get(question.question_id).answer_text == "yes"
    assert restored.get(question.question_id).status == "answered"
    assert len(answers(root)) == 1


def test_two_stale_clients_publish_one_answer_and_both_observe_it(tmp_path):
    root = tmp_path / "session"
    first = QuestionStore(root)
    question = first.ask(text="Select the target", step=1)
    stale = QuestionStore(root)
    first.answer(question.question_id, text="first accepted")
    with pytest.raises(QuestionError, match="already answered differently"):
        stale.answer(question.question_id, text="late conflicting answer")
    assert answers(root) == [{"kind": "answer", "question_id": question.question_id,
                             "option_id": None, "text": "first accepted"}]
    assert stale.get(question.question_id).answer_text == "first accepted"
    assert stale.pending() == []


def test_matching_answer_from_stale_client_is_idempotent_on_disk(tmp_path):
    root = tmp_path / "session"
    first = QuestionStore(root)
    question = first.ask(text="Continue?", step=1)
    stale = QuestionStore(root)
    first.answer(question.question_id, text="yes")
    assert stale.answer(question.question_id, text="yes").status == "answered"
    assert len(answers(root)) == 1


def test_separate_processes_with_stale_snapshots_share_one_durable_winner(tmp_path):
    root = tmp_path / "session"
    original = QuestionStore(root)
    question = original.ask(text="Choose in one client", step=1)
    script = """import json, sys
from pathlib import Path
from sqwidix.questions import QuestionError, QuestionStore
store = QuestionStore(Path(sys.argv[1]))
print('ready', flush=True)
sys.stdin.readline()
try:
    store.answer(sys.argv[2], text=sys.argv[3])
    result = 'accepted'
except QuestionError:
    result = 'conflict'
print(json.dumps({'result': result, 'accepted': store.get(sys.argv[2]).answer_text}), flush=True)
"""
    processes = []
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        for index in range(2):
            process = subprocess.Popen([sys.executable, "-B", "-c", script, str(root), question.question_id, f"process-{index}"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, env=env)
            processes.append(process)
            assert process.stdout.readline().strip() == "ready"
        for process in processes:
            process.stdin.write("answer\n")
            process.stdin.flush()
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=5)
            assert process.returncode == 0, stderr
            results.append(json.loads(stdout))
        assert sorted(result["result"] for result in results) == ["accepted", "conflict"]
        assert len(answers(root)) == 1
        assert results[0]["accepted"] == results[1]["accepted"]
        assert original.get(question.question_id).answer_text == results[0]["accepted"]
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=3)


def test_simultaneous_independent_stores_keep_one_durable_winner(tmp_path):
    root = tmp_path / "session"
    original = QuestionStore(root)
    question = original.ask(text="Which branch?", step=1)
    stores = [QuestionStore(root), QuestionStore(root)]
    barrier = Barrier(2)

    def decide(index):
        barrier.wait(timeout=3)
        try:
            stores[index].answer(question.question_id, text=f"client-{index}")
            return index
        except QuestionError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(decide, [0, 1]))
    winners = [value for value in results if value is not None]
    assert len(winners) == 1
    assert len(answers(root)) == 1
    assert original.get(question.question_id).answer_text == f"client-{winners[0]}"
    assert original.pending() == []
