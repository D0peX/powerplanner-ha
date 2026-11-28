"""Price series parsing: turn connector payloads into a contiguous 15-minute series.

Pure Python. The HA layer calls the price source (an action such as `tibber.get_prices`, or a
sensor attribute with a forecast list) and passes the raw payload here.

Formats handled:
  - `tibber.get_prices` action response (checked 28 Nov 2026, HA 2026.11):
        {"prices": {<home name or "null">: [{"start_time": ISO, "price": float}, ...]}}
    Quarter resolution, all-in import price incl. VAT (consistent with the price sensor's
    hourly state; verify against an invoice). The home key is the Tibber home nickname and
    is "null" when unset.
  - Generic list of dicts with configurable start/price keys (Nord Pool style
    `{"start": ..., "value": ...}` etc.), any resolution that is a multiple of 15 min.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .models import QUARTER
from .timeseries import resample_to_quarters

Point = Tuple[datetime, float]

START_KEYS = ("start_time", "start", "startsAt", "from", "time")
PRICE_KEYS = ("price", "value", "total", "price_eur_kwh")


def _parse_ts(v: Any) -> datetime:
    ts = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    if ts.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {v!r}")
    return ts.astimezone(timezone.utc)  # UTC internally: aware arithmetic stays exact on DST days


def _pick(d: Mapping[str, Any], keys: Sequence[str], what: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    raise ValueError(f"no {what} key in {sorted(d)} (tried {list(keys)})")


def parse_price_list(items: Iterable[Mapping[str, Any]], start_key: Optional[str] = None,
                     price_key: Optional[str] = None) -> List[Point]:
    """List of {start, price} dicts -> sorted, de-duplicated points. Skips null prices."""
    out: Dict[datetime, float] = {}
    for it in items:
        start = it[start_key] if start_key else _pick(it, START_KEYS, "start")
        try:
            raw = it[price_key] if price_key else _pick(it, PRICE_KEYS, "price")
        except (KeyError, ValueError):
            continue
        if raw is None or raw in ("unavailable", "unknown", ""):
            continue
        out[_parse_ts(start)] = float(raw)
    return sorted(out.items())


def parse_tibber_get_prices(response: Mapping[str, Any], home: Optional[str] = None) -> List[Point]:
    """Points from a `tibber.get_prices` response. With several homes, `home` is required."""
    homes = response.get("prices")
    if not isinstance(homes, Mapping) or not homes:
        raise ValueError("response has no 'prices' mapping")
    if home is None:
        if len(homes) > 1:
            raise ValueError(f"several homes in response, choose one of {sorted(homes)}")
        home = next(iter(homes))
    return parse_price_list(homes[home])


def detect_resolution(points: Sequence[Point]) -> timedelta:
    """Smallest step between consecutive points (15 or 60 min in practice)."""
    if len(points) < 2:
        return QUARTER
    step = min(b[0] - a[0] for a, b in zip(points, points[1:]))
    if step <= timedelta(0) or step % QUARTER:
        raise ValueError(f"unsupported price resolution {step}")
    return step


def to_quarters(points: Sequence[Point]) -> List[Point]:
    """Resample to 15 minutes and cut at the first gap.

    A series with a hole is truncated there: the planner needs a contiguous horizon, and
    guessing missing prices would violate "never assume tomorrow is free" (CLAUDE.md section 4).
    """
    if not points:
        return []
    points = sorted((t.astimezone(timezone.utc), v) for t, v in points)
    step = detect_resolution(points)
    q = resample_to_quarters(points, step)
    for i in range(1, len(q)):
        if q[i][0] - q[i - 1][0] != QUARTER:
            return q[:i]
    return q


def known_horizon(points: Sequence[Point], now: datetime) -> List[Point]:
    """Quarter series from the quarter containing `now` onwards."""
    return [p for p in to_quarters(points) if p[0] + QUARTER > now]
