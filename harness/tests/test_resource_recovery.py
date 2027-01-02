"""P023: fresh sustained recovery, not threshold noise, restores local issuance."""

from dataclasses import replace

import pytest

from sqwidix import resource_passport as resources


def observation(tmp_path, at, *, ram=8192, load=0.0):
    return replace(resources.measure_resources(tmp_path / "workspace"), observed_at=float(at), cpu_count=8,
                   load1=load, ram_total_bytes=16384 * 1024 * 1024,
                   ram_available_bytes=ram * 1024 * 1024)


def governor():
    cls = getattr(resources, "ResourceGovernor", None)
    assert cls is not None, "one fresh sample is not a stable recovery policy"
    return cls(max_slots=4)


def test_normal_peak_noise_normal_recovers_one_slot_at_a_time(tmp_path):
    control = governor()
    trace = []
    for at, ram in [(0, 8192), (1, 16), (2, 800), (3, 16), (4, 8192),
                    (8, 8192), (9, 8192), (14, 8192), (19, 8192), (24, 8192)]:
        trace.append(control.observe(observation(tmp_path, at, ram=ram), float(at)).slots)
    assert trace == [4, 0, 0, 0, 0, 0, 1, 2, 3, 4]
    assert control.state() == {"schema": 1, "slots": 4, "limited": False, "max_slots": 4}


def test_duplicate_stale_and_unknown_samples_do_not_earn_recovery(tmp_path):
    control = governor()
    control.observe(observation(tmp_path, 1, ram=16), 1.0)
    fresh = observation(tmp_path, 2)
    assert control.observe(fresh, 2.0).slots == 0
    assert control.observe(fresh, 7.0).slots == 0, "re-reading the same snapshot cannot release a slot"
    assert control.observe(fresh, 30.0).slots == 0
    assert control.observe(observation(tmp_path, 31), 31.0).slots == 0
    assert control.observe(observation(tmp_path, 36), 36.0).slots == 1
    unknown = replace(observation(tmp_path, 37), ram_available_bytes=None)
    assert control.observe(unknown, 37.0).slots == 0


def test_restored_pressure_cannot_inherit_an_old_healthy_streak(tmp_path):
    control = governor()
    control.observe(observation(tmp_path, 1, ram=16), 1.0)
    control.observe(observation(tmp_path, 2), 2.0)
    saved = control.state()
    again = governor()
    again.restore(saved)
    assert again.observe(observation(tmp_path, 100), 100.0).slots == 0
    assert again.observe(observation(tmp_path, 105), 105.0).slots == 1


@pytest.mark.parametrize("state", [{"schema": True, "slots": 4, "limited": False},
                                  {"schema": 1, "slots": -1, "limited": True},
                                  {"schema": 1, "slots": 4, "limited": "no"},
                                  {"schema": 1, "slots": 4, "limited": False, "future": 1}])
def test_malformed_governor_state_is_not_free_capacity(state):
    with pytest.raises(ValueError):
        governor().restore({"max_slots": 4, **state})


def test_duplicate_polling_cannot_hide_a_gap_between_unique_observations(tmp_path):
    control = governor()
    control.observe(observation(tmp_path, 0, ram=16), 0.0)
    healthy = observation(tmp_path, 1)
    assert control.observe(healthy, 1.0).slots == 0
    assert control.observe(healthy, 16.0).slots == 0
    assert control.observe(observation(tmp_path, 31), 31.0).slots == 0
    assert control.observe(observation(tmp_path, 36), 36.0).slots == 1


def test_next_slot_needs_its_own_exit_margin_for_the_full_healthy_window(tmp_path):
    control = governor()
    control.observe(observation(tmp_path, 0, ram=16), 0.0)
    assert control.observe(observation(tmp_path, 1, ram=1024), 1.0).slots == 0
    assert control.observe(observation(tmp_path, 6, ram=1024), 6.0).slots == 1
    assert control.observe(observation(tmp_path, 11, ram=1280), 11.0).slots == 1
    assert control.observe(observation(tmp_path, 16, ram=1280), 16.0).slots == 2


@pytest.mark.parametrize("old,new", [(4, 2), (2, 4)])
def test_reconfigured_cap_restores_without_restoring_old_capacity(old, new, tmp_path):
    cls = resources.ResourceGovernor
    previous = cls(max_slots=old)
    again = cls(max_slots=new)
    again.restore(previous.state())
    assert again.observe(observation(tmp_path, 1), 1.0).slots == 0
    assert again.observe(observation(tmp_path, 6), 6.0).slots == 1
