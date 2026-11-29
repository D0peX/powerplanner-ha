"""Load follower: setpoints from live P1 (core/follow.py)."""

from __future__ import annotations

from conftest import reference_battery

from core.dispatch import Dispatch
from core.follow import FollowerConfig, LoadFollower
from core.models import Mode

BAT = reference_battery()
DIS = Dispatch(Mode.DISCHARGE, True, 1000, BAT.e_min + 0.5)
ABS = Dispatch(Mode.ABSORB_PV, True, -1500, BAT.e_max - 0.5)


def test_discharge_follows_load_capped_and_never_exports():
    f = LoadFollower(BAT)
    assert f.update(DIS, 600, 0, 3.0).watts == 575  # 600 W load, 25 W bias
    assert f.update(DIS, 1500, 575, 3.0).watts == 1000  # load 2075 W, capped at 1000
    # load drops to 300 W while battery gives 1000 -> P1 shows export of 700 W
    assert f.update(DIS, -700, 1000, 3.0).watts == 275


def test_discharge_stops_at_floor_and_stays_stopped():
    f = LoadFollower(BAT)
    f.update(DIS, 800, 0, 3.0)
    sp = f.update(DIS, 800, 775, DIS.limit_kwh + 0.01)
    assert sp.watts == 0 and sp.reason == "at_floor"
    assert f.update(DIS, 1600, 0, DIS.limit_kwh + 0.01).watts == 0  # no 1-minute bounce (test 4)


def test_absorb_takes_surplus_only():
    f = LoadFollower(BAT)
    assert f.update(ABS, -900, 0, 2.0).watts == -875  # 900 W surplus
    assert f.update(ABS, 400, -875, 2.0).watts == -450  # surplus fell to 475 W
    assert f.update(ABS, 300, 0, 2.0).watts == 0  # no surplus: never charge from grid


def test_deadband_and_ramp():
    f = LoadFollower(BAT, FollowerConfig(deadband_w=50, max_step_w=300))
    assert f.update(DIS, 900, 0, 3.0).watts == 300
    assert f.update(DIS, 600, 300, 3.0).watts == 600
    assert f.update(DIS, 30, 600, 3.0).watts == 600  # change of 25 W < deadband


def test_idle_and_fixed_charge():
    f = LoadFollower(BAT)
    assert f.update(Dispatch(Mode.IDLE, False, 0, None), 500, 0, 3.0).watts == 0
    f2 = LoadFollower(BAT, FollowerConfig(max_step_w=5000))
    assert f2.update(Dispatch(Mode.CHARGE_GRID, False, -1200, 4.0), 500, 0, 3.0).watts == -1200


def test_profiles_smooth_ignores_a_spike_more_than_aggressive():
    from core.follow import response_profile
    agg, smo = LoadFollower(BAT, response_profile("aggressive")), LoadFollower(BAT, response_profile("smooth"))
    for f in (agg, smo):
        f.update(DIS, 400, 0, 3.0)
    a = agg.update(DIS, 2400, agg.last, 3.0).watts  # kettle: +2000 W
    s = smo.update(DIS, 2400, smo.last, 3.0).watts
    assert a == 1000 and s < 700


def test_split_setpoint_over_units():
    from core.follow import split_setpoint
    assert split_setpoint(1500, [1000, 2000]) == [500, 1000]
    assert split_setpoint(5000, [1000, 1000]) == [1000, 1000]
    assert split_setpoint(0, [1000]) == [0.0]


def test_self_consume_safe_mode_both_directions():
    f = LoadFollower(BAT, FollowerConfig(max_step_w=5000))
    sc = Dispatch(Mode.SELF_CONSUME, True, 0, None)
    assert f.update(sc, 600, 0, 3.0).watts == 575
    f2 = LoadFollower(BAT, FollowerConfig(max_step_w=5000))
    assert f2.update(sc, -800, 0, 3.0).watts == -775
