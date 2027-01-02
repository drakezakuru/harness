"""P024: real sidecar routes equal model IDs by their configured endpoint, not ID alone."""

import json
from pathlib import Path

from test_sidecar_http_subprocess import MODEL, _launch, _mock_provider


def test_same_model_id_on_two_endpoints_keeps_the_optional_light_route_separate(tmp_path: Path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    (work / "input.txt").write_text("separate light endpoint proof\n")
    cfg = tmp_path / "sqwidix.toml"
    with _mock_provider([
        ("spawn", {"role": "researcher", "goal": "Locate input.txt"}),
        ("wait_children", {}),
        ("finish", {"summary": "Reader receipt collected"}),
        ("finish", {"summary": "Unexpected main-route child"}),
    ]) as (main_url, main_calls), _mock_provider([
        ("read", {"path": "input.txt"}), ("finish", {"summary": "Separate light endpoint read"}),
    ]) as (light_url, light_calls):
        cfg.write_text(f'[model]\nbase_url = "{main_url}"\nmodel = "{MODEL}"\ntimeout = 3\n'
                       f'[model.mini]\nbase_url = "{light_url}"\nmodel = "{MODEL}"\ntimeout = 3\n'
                       f'[workspace]\nroot = {json.dumps(str(work))}\n'
                       f'[session]\ndir = {json.dumps(str(tmp_path / "sessions"))}\n'
                       '[jev]\nmode = "off"\n[cycle]\nprofile = "simple"\n')
        with _launch(cfg, work, home) as sidecar:
            sidecar.event("ready")
            sidecar.command("start", cycle="c-light-endpoint", session="s-light-endpoint", resume=False,
                            workspace=str(work), goal="Collect a short read-only child observation", role="lead",
                            permission="full", network="denied", plan_before_edit=False,
                            deadline={"kind": "minutes", "minutes": 1}, limits={"steps": 12, "seconds": 30})
            done = sidecar.event("finished")
            sidecar.command("shutdown")
            assert sidecar.process.wait(timeout=8) == 0
    assert light_calls == ["read", "finish"], "a shared Model ID does not identify the provider route"
    assert main_calls == ["spawn", "wait_children", "finish"]
    assert done["partial"] is False and done["stop_reason"] == "finish"
    assert (work / "input.txt").read_text() == "separate light endpoint proof\n"
