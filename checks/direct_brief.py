"""P026 installed brief isolation and M parent reconnect after completed children.

python3 -I -B checks/direct_brief.py /absolute/engine/bin/sqwidix /new/output
Only synthetic loopback HTTP, separate HOME and workspace; no real keys.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
MARKER = "## Контракт ребёнка\n"


def act(name, **params):
    return {"action": name, "params": params}


class Provider:
    def __init__(self, replies):
        self.replies, self.posts, self.problems = list(replies), [], []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.send(200, {"data": [{"id": "brief-fixture"}]})

            def send(self, status, body):
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.posts.append(data)
                if data.get("model") != "brief-fixture" or not data.get("messages") or {
                        "max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(data) or not owner.replies:
                    owner.problems.append("unexpected model, ceilings or extra POST")
                    self.send(400, {})
                    return
                reply = owner.replies.pop(0)
                if reply is None:
                    self.send(401, {"error": {"code": "access_denied", "message": "synthetic parent delivery pause"}})
                else:
                    self.send(200, {"choices": [{"message": {"content": json.dumps(reply)}}],
                                    "usage": {"prompt_tokens": 19, "completion_tokens": 9}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()


def host_contract(messages):
    blocks = [row["content"].partition(MARKER)[2] for row in messages if MARKER in row["content"]]
    assert len(blocks) == 1
    return json.JSONDecoder().raw_decode(blocks[0])[0]


def main(cli, destination):
    destination.mkdir(mode=0o700)
    Connection = runpy.run_path(str(ROOT / "checks/direct_headroom.py"))["Connection"]
    delegation = runpy.run_path(str(ROOT / "checks/direct_delegation.py"))
    fixture = json.loads((ROOT / "checks/fixtures/direct-s.json").read_text())
    results = []
    for case in ("brief", "M-parent-reconnect"):
        root = destination / case
        root.mkdir(mode=0o700)
        for leaf in ("home", "temp", "work", "other-project"):
            (root / leaf).mkdir(mode=0o700)
        work = root / "work"
        (work / "value.txt").write_text("42\n")
        (work / "parent.txt").write_text("ROOT-PRIVATE-OBSERVATION-P026\n")
        (root / "other-project/notes.txt").write_text("OTHER-PROJECT-NOTES-P026\n")
        env = dict(HOME=str(root / "home"), TMPDIR=str(root / "temp"), PATH=os.defpath,
                   LANG="C.UTF-8", PYTHONDONTWRITEBYTECODE="1")
        brief = {"objective": "Inspect value.txt only", "files": ["value.txt"],
                 "done_when": ["Report 42"], "checks": ["value-check"]}
        if case == "brief":
            replies = [act("read", path="parent.txt"),
                       act("spawn", role="unknown-p026", goal="Keep this description", brief=brief),
                       act("spawn", role="researcher", goal="Inspect value.txt", brief=brief,
                           limits={"seconds": 40, "steps": 6}, task_id="reader"),
                       act("wait_children"), act("read", path="value.txt"),
                       act("finish", summary="Child observed 42"), act("finish", summary="Parent checked 42")]
        else:
            (work / "calc.py").write_text(fixture["before"])
            (work / "test_calc.py").write_text(fixture["test"] + fixture["boundaries"])
            (work / "totals.py").write_text(delegation["TOTALS_BEFORE"])
            (work / "check_integration.py").write_text(delegation["INTEGRATION"])
            replies = [act("spawn", role="coder", goal="Fix calc.py only", task_id="price", brief={
                           "objective": "Fix price", "files": ["calc.py"], "done_when": ["199 at 10 percent gives 179"], "checks": ["integration"]}),
                       act("spawn", role="coder", goal="Fix totals.py only", task_id="csv", brief={
                           "objective": "Parse semicolon CSV", "files": ["totals.py"], "done_when": ["279 and line 2"], "checks": ["integration"]}),
                       act("wait_children"),
                       act("read", path="calc.py"), act("write", path="calc.py", content=fixture["after"]),
                       act("finish", summary="PRICE-PART-READY-P026"),
                       act("read", path="totals.py"), act("write", path="totals.py", content=delegation["TOTALS_AFTER"]),
                       act("finish", summary="CSV-PART-READY-P026"), None,
                       act("read", path="calc.py"), act("read", path="totals.py"),
                       act("finish", summary="Parent checked both retained parts")]
        with Provider(replies) as provider:
            config = root / "sqwidix.toml"
            body = (f'[model]\nbase_url = "{provider.url}"\nmodel = "brief-fixture"\ntimeout = 5\n'
                    f'[workspace]\nroot = {json.dumps(str(work))}\n[session]\ndir = {json.dumps(str(root / "sessions"))}\n'
                    '[jev]\nmode = "off"\n[cycle]\nprofile = "simple"\n')
            policy = {}
            if case != "brief":
                command = (str(cli.with_name("python")), "-B", "check_integration.py")
                digest = subprocess.run([str(cli.with_name("python")), "-I", "-B", "-c",
                    "import sys; from sqwidix.verification import compute_allowlist_sha256; print(compute_allowlist_sha256({'integration': tuple(sys.argv[1:])}))", *command],
                    env=env, capture_output=True, text=True, check=True, timeout=8).stdout.strip()
                body += '[verification.allowlist]\nintegration = ' + json.dumps(list(command)) + '\n'
                policy = {"verification_policy": {"allowlist_sha256": digest, "review": False, "max_verify_retries": 0}}
            config.write_text(body)
            receipts = []
            status_children = []
            resumed_input = None
            for phase, resume in enumerate((False,) if case == "brief" else (False, True)):
                posts_before = len(provider.posts)
                with (root / f"sidecar-{phase}.stderr").open("x") as errors, subprocess.Popen(
                    [str(cli), "sidecar", "--json", "--config", str(config)], cwd=root, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                    text=True, encoding="utf-8", bufsize=1,
                ) as process:
                    connection = Connection(process)
                    try:
                        connection.event("ready")
                        connection.command("start", cycle=f"c-{case}", session=f"s-{case}", resume=resume,
                            workspace=str(work), goal="Root private plan ROOT-PRIVATE-PLAN-P026; delegate only the scoped files",
                            role="lead", permission="full", network="denied", plan_before_edit=False,
                            deadline={"kind": "minutes", "minutes": 1}, limits={"steps": 30, "seconds": 55}, **policy)
                        receipt = connection.event("finished")
                        receipts.append({"partial": receipt["partial"], "stop_reason": receipt["stop_reason"]})
                        status = connection.command("status")
                        status_children.append(len(status["children"]))
                        if not resume:
                            assert len(status["children"]) == (1 if case == "brief" else 2)
                        connection.command("shutdown")
                        expected_exit = 1 if case != "brief" and not resume else 0
                        assert process.wait(timeout=8) == expected_exit
                    finally:
                        if process.poll() is None:
                            process.stdin.close()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.terminate()
                                process.wait(timeout=5)
                        connection.reader.join(timeout=2)
                if resume:
                    resumed_input = provider.posts[posts_before]["messages"]
            assert provider.problems == [] and provider.replies == []
            session = root / "sessions" / f"s-{case}"
            rows = [json.loads(line) for line in (session / "session.jsonl").read_text().splitlines()]
            queries = [json.loads(line) for line in (session / "queries.jsonl").read_text().splitlines()]
            starts = [row for row in rows if row.get("kind") == "agent_started" and row.get("agent") != "root"]
            child_posts = [data for data in provider.posts if any(
                MARKER in row.get("content", "") for row in data["messages"])]
            contracts = [host_contract(data["messages"]) for data in child_posts]
            for data in child_posts:
                text = json.dumps(data["messages"], ensure_ascii=False)
                assert "ROOT-PRIVATE-PLAN-P026" not in text and "ROOT-PRIVATE-OBSERVATION-P026" not in text
                assert "OTHER-PROJECT-NOTES-P026" not in text and "checks:" in text and "files:" in text
            assert all(0 < item["remaining_seconds"] <= 55 and item["remaining_steps"] > 0 for item in contracts)
            assert all(not {"spawn", "wait_children", "ask_user"}.intersection(item["allowed_tools"]) for item in contracts)
            for query, data in zip(queries, provider.posts):
                assert query["messages"] == data["messages"]
            assert len(queries) == len(provider.posts)
            if case == "brief":
                assert len(starts) == 1 and len(child_posts) == 2
                assert "неизвестная роль" in json.dumps(provider.posts[2]["messages"], ensure_ascii=False)
                assert all(item["remaining_seconds"] <= 40 and item["remaining_steps"] <= 6 for item in contracts)
                assert all("write" not in item["allowed_tools"] for item in contracts)
                assert receipts == [{"partial": False, "stop_reason": "finish"}]
            else:
                assert len(starts) == 2 and len(child_posts) == 6 and resumed_input is not None
                text = json.dumps(resumed_input, ensure_ascii=False)
                assert text.count("PRICE-PART-READY-P026") == text.count("CSV-PART-READY-P026") == 1
                assert (work / "integration-receipt.txt").read_text() == "279; line 2 rejected; unit tests passed\n"
                assert receipt["evidence"][0]["status"] == "pass"
                assert receipts == [{"partial": True, "stop_reason": "model_error"}, {"partial": False, "stop_reason": "finish"}]
            results.append({"case": case, "provider_posts": len(provider.posts), "child_starts": len(starts),
                            "child_requests": len(child_posts), "contracts": contracts, "receipts": receipts,
                            "status_child_counts_by_process": status_children,
                            "exact_query_journal_match": True, "parent_context_not_copied": True,
                            "other_project_notes_absent": True, "resumed_child_receipts_once": resumed_input is not None,
                            "integration": "279; line 2 rejected; unit tests passed" if case != "brief" else "42 observed"})
    output = {"schema": 1, "card": "P026", "profiles": results,
              "scope": "installed ordinary sidecar, parent model-delivery failure then explicit fresh-process Resume; no forced worker loss or parallel-conflict claim"}
    target = destination / "brief.json"
    target.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"output": str(target), "cases": [{"case": row["case"], "posts": row["provider_posts"], "children": row["child_starts"]} for row in results]}))


if __name__ == "__main__":
    if len(sys.argv) != 3 or not __debug__:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]).absolute(), Path(sys.argv[2]).absolute())
