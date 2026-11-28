from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from conftest import make_intervals, reference_battery

from core import reasons
from core.models import QUARTER, Mode
from core.planner import plan
from core.prices import detect_resolution, known_horizon, parse_price_list, parse_tibber_get_prices, to_quarters
from core.solar import p90_from_p50, solar_noon, spread_total, sun_elevation_deg

AMS = ZoneInfo("Europe/Amsterdam")
# Generic Dutch location (centre of the country), not the household's.
LAT, LON = 52.1, 5.3


def tibber_response(prices, day="2026-11-28", home="null"):
    t0 = datetime.fromisoformat(f"{day}T00:00:00+01:00")
    return {"prices": {home: [
        {"start_time": (t0 + i * QUARTER).isoformat(timespec="milliseconds"), "price": p}
        for i, p in enumerate(prices)]}}


def test_tibber_get_prices_format():
    r = tibber_response([0.3776, 0.3643, 0.3777, 0.3798])
    pts = parse_tibber_get_prices(r)
    assert len(pts) == 4 and pts[1] == (datetime(2026, 11, 27, 23, 15, tzinfo=timezone.utc), 0.3643)
    assert detect_resolution(pts) == QUARTER


def test_tibber_several_homes_requires_choice():
    r = tibber_response([0.3])
    r["prices"]["holiday home"] = r["prices"]["null"]
    with pytest.raises(ValueError):
        parse_tibber_get_prices(r)
    assert parse_tibber_get_prices(r, home="holiday home")


def test_generic_hourly_list_resampled_and_nulls_skipped():
    t0 = datetime(2026, 11, 28, tzinfo=AMS)
    items = [{"start": (t0 + timedelta(hours=i)).isoformat(), "value": v}
             for i, v in enumerate([0.10, 0.20, None, 0.40])]
    pts = parse_price_list(items)
    assert len(pts) == 3
    q = to_quarters(pts)
    assert len(q) == 8  # truncated at the hole (02:00 missing): never guess a price


def test_dst_day_has_100_quarters():
    t0 = datetime(2026, 10, 25, tzinfo=AMS)  # last Sunday of October: 25 hours
    end = datetime(2026, 10, 26, tzinfo=AMS)
    n = int((end.astimezone(timezone.utc) - t0.astimezone(timezone.utc)) / QUARTER)
    assert n == 100
    t0u = t0.astimezone(timezone.utc)
    pts = [((t0u + i * QUARTER).astimezone(AMS), 0.3) for i in range(n)]  # local stamps, offset changes
    assert len(to_quarters(pts)) == 100


def test_known_horizon_starts_at_current_quarter():
    pts = parse_tibber_get_prices(tibber_response([0.3] * 96))
    now = datetime(2026, 11, 28, 17, 20, tzinfo=AMS)
    h = known_horizon(pts, now)
    assert h[0][0] == datetime(2026, 11, 28, 17, 15, tzinfo=AMS) and len(h) == 27


# Real quarter prices of 28 Nov 2026 (market data incl. supplier fee, tax and VAT; not personal).
DAY_28_NOV = [
    0.3776, 0.3643, 0.3777, 0.3798, 0.38, 0.3856, 0.3845, 0.382, 0.3775, 0.3723, 0.3778, 0.3773,
    0.3749, 0.3733, 0.3743, 0.3743, 0.3733, 0.372, 0.3723, 0.3722, 0.3714, 0.3709, 0.3704, 0.3709,
    0.3635, 0.3566, 0.3562, 0.3577, 0.3659, 0.3682, 0.3703, 0.3721, 0.387, 0.386, 0.384, 0.3785,
    0.3863, 0.3829, 0.3717, 0.3661, 0.3637, 0.3555, 0.3495, 0.3418, 0.3429, 0.3377, 0.3359, 0.3356,
    0.337, 0.3346, 0.3335, 0.3348, 0.338, 0.3383, 0.3418, 0.3468, 0.3478, 0.3514, 0.36, 0.3648,
    0.3656, 0.3686, 0.3772, 0.3887, 0.3835, 0.3937, 0.3923, 0.3977, 0.4016, 0.4127, 0.4087, 0.3968,
    0.3913, 0.3865, 0.3768, 0.3595, 0.3698, 0.3595, 0.3671, 0.3659, 0.3646, 0.3582, 0.3549, 0.3501,
    0.3584, 0.3533, 0.3509, 0.3469, 0.3574, 0.3536, 0.3446, 0.3414, 0.3409, 0.3344, 0.3334, 0.328,
]


def test_28_nov_real_day_is_idle_with_reason():
    """Worked example of CLAUDE.md section 2 on the real series: thin margin -> IDLE with a reason."""
    pts = parse_tibber_get_prices(tibber_response(DAY_28_NOV))
    q = to_quarters(pts)
    assert len(q) == 96
    ivs = make_intervals([p for _, p in q], load=0.3, start=q[0][0])
    bat = reference_battery(wear_eur_per_kwh=0.040)
    p = plan(ivs, bat, soc_kwh=bat.e_min)
    assert all(x.mode != Mode.CHARGE_GRID for x in p.quarters)
    assert any(x.reason == reasons.IDLE_MARGIN_TOO_LOW for x in p.quarters)


def test_sun_elevation_sanity():
    noon = datetime(2026, 6, 21, 13, 40, tzinfo=AMS)  # solar noon NL ~13:40 CEST
    assert 58 < sun_elevation_deg(noon, LAT, LON) < 62
    assert sun_elevation_deg(datetime(2026, 12, 21, 12, 40, tzinfo=AMS), LAT, LON) == pytest.approx(14.4, abs=1.0)
    assert sun_elevation_deg(datetime(2026, 11, 28, 2, 0, tzinfo=AMS), LAT, LON) < 0


def test_spread_remaining_today_over_sun_shape():
    now = datetime(2026, 11, 28, 10, 0, tzinfo=AMS)
    qs = [now + i * QUARTER for i in range(56)]  # until 24:00
    p50 = spread_total(2.0, qs, LAT, LON)
    assert sum(v for _, v in p50) == pytest.approx(2.0)
    peak = max(p50, key=lambda x: x[1])[0].astimezone(AMS)
    assert 12 <= peak.hour <= 13
    assert all(v == 0 for t, v in p50 if t.astimezone(AMS).hour >= 17)
    p90 = p90_from_p50(p50)
    assert sum(v for _, v in p90) == pytest.approx(0.6)


def test_remaining_after_sunset_is_dropped():
    qs = [datetime(2026, 11, 28, 20, 0, tzinfo=AMS) + i * QUARTER for i in range(16)]
    assert sum(v for _, v in spread_total(0.4, qs, LAT, LON)) == 0


def test_peak_time_shift_moves_curve():
    day = datetime(2026, 11, 29, tzinfo=AMS)
    qs = [day + i * QUARTER for i in range(96)]
    noon = solar_noon(day, LAT, LON)
    assert 12 <= noon.astimezone(AMS).hour <= 13
    shifted = spread_total(2.0, qs, LAT, LON, shift=timedelta(hours=1))
    peak = max(shifted, key=lambda x: x[1])[0] + QUARTER / 2
    assert (peak - noon) == pytest.approx(timedelta(hours=1), abs=timedelta(minutes=15))
    assert sum(v for _, v in shifted) == pytest.approx(2.0)
