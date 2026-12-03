from __future__ import annotations

import os
from pathlib import Path

from harness.cycle import CycleRegistry, GlobalCycleRegistry


def test_cross_folder_global_stop_and_stop_all(tmp_path: Path) -> None:
    sdir = tmp_path / "state"
    ws1 = tmp_path / "proj_alpha"
    ws2 = tmp_path / "proj_beta"
    ws1.mkdir()
    ws2.mkdir()

    r1 = CycleRegistry(ws1, state_dir=sdir)
    r2 = CycleRegistry(ws2, state_dir=sdir)
    t1, _ = r1.claim("c-alpha", "s-alpha")
    t2, _ = r2.claim("c-beta", "s-beta")
    greg = GlobalCycleRegistry(sdir)
    try:
        greg.register(t1)
        greg.register(t2)
        active = greg.list_active()
        assert {item["cycle_id"] for item in active} == {"c-alpha", "c-beta"}

        # Trigger stop for alpha from beta's context
        assert greg.stop_cycle("c-alpha") is True
        alpha_entry = next(x for x in greg.list_active() if x["cycle_id"] == "c-alpha")
        beta_entry = next(x for x in greg.list_active() if x["cycle_id"] == "c-beta")
        assert GlobalCycleRegistry.is_stop_signaled(Path(alpha_entry["stop_signal_path"])) is True
        assert GlobalCycleRegistry.is_stop_signaled(Path(beta_entry["stop_signal_path"])) is False

        stopped_all = greg.stop_all()
        assert set(stopped_all) == {"c-alpha", "c-beta"}
        assert GlobalCycleRegistry.is_stop_signaled(Path(beta_entry["stop_signal_path"])) is True

        greg.unregister("c-alpha")
        greg.unregister("c-beta")
        assert greg.list_active() == []
    finally:
        os.close  # keep import clean
        r1.release(t1, status="stopped")
        r2.release(t2, status="stopped")
