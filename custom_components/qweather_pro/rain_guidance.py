"""Conservative same-local-day rain guidance from observations and hourly forecasts."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone, tzinfo
from math import isfinite

from .condition import CONDITION_MAP

RAIN_STATES: frozenset[str] = frozenset(
    {"rain_expected", "no_rain_expected", "unconfirmed"}
)
RAIN_ICON_CODES: frozenset[str] = frozenset(
    str(code) for code in (*range(300, 319), 350, 351, 399)
)
RAIN_CONDITIONS: frozenset[str] = frozenset(
    {"rainy", "pouring", "lightning-rainy", "snowy-rainy"}
)
INTERPRETABLE_WEATHER_CODES: frozenset[str] = frozenset(CONDITION_MAP) - {"999"}


def _as_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _is_finite_number(value: object) -> bool:
    """Return whether a provider value is a finite number (excluding booleans)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
    )


def _has_rain_code(weather: Mapping[str, object]) -> bool:
    condition = weather.get("condition")
    return str(weather.get("icon")) in RAIN_ICON_CODES or (
        isinstance(condition, str) and condition in RAIN_CONDITIONS
    )


def _has_rain_evidence(hour: Mapping[str, object]) -> bool:
    """Return True for explicit rain probability >= 30%, precip > 0, or rain icon/condition."""
    probability = hour.get("precipitation_probability")
    precipitation = hour.get("native_precipitation")
    return (
        (_is_finite_number(probability) and probability >= 30)
        or (_is_finite_number(precipitation) and precipitation > 0)
        or _has_rain_code(hour)
    )


def _expected_hours(local_now: datetime) -> set[datetime]:
    """List every remaining local whole-hour timestamp of local_now's calendar day."""
    first_hour = local_now.replace(minute=0, second=0, microsecond=0)
    target_date = local_now.date()
    tz = local_now.tzinfo
    expected: set[datetime] = set()
    cursor_utc = first_hour.astimezone(timezone.utc)
    while True:
        local_dt = cursor_utc.astimezone(tz)
        if local_dt.date() > target_date:
            break
        if local_dt.date() == target_date:
            expected.add(local_dt)
        cursor_utc += timedelta(hours=1)
    return expected


def _has_interpretable_weather_code(weather: Mapping[str, object]) -> bool:
    """Confirm the provider supplied a known, non-unknown weather icon code."""
    return str(weather.get("icon")) in INTERPRETABLE_WEATHER_CODES


def daily_rain_guidance(
    hourly: object,
    *,
    hourly_available: bool,
    now: datetime,
    local_time_zone: tzinfo | None = None,
    current_weather: Mapping[str, object] | None = None,
    current_available: bool = False,
) -> dict[str, str]:
    """Return conservative same-local-day rain state and window_end ISO timestamp."""
    tz = local_time_zone or now.tzinfo
    if tz is None:
        raise ValueError("daily_rain_guidance requires a timezone-aware clock or local_time_zone")
    local_now = now.astimezone(tz)
    end = local_now.replace(hour=23, minute=59, second=59, microsecond=999999)
    window_end = end.isoformat()

    valid_current = (
        current_available
        and isinstance(current_weather, Mapping)
        and bool(current_weather)
    )
    precip = current_weather.get("precip") if valid_current else None
    if valid_current and current_weather is not None and (
        (_is_finite_number(precip) and precip > 0) or _has_rain_code(current_weather)
    ):
        return {"state": "rain_expected", "window_end": window_end}

    if not hourly_available or not isinstance(hourly, list):
        return {"state": "unconfirmed", "window_end": window_end}

    first_hour = local_now.replace(minute=0, second=0, microsecond=0)
    expected = _expected_hours(local_now)
    candidates: dict[datetime, Mapping[str, object]] = {}
    malformed_hour = False
    for item in hourly:
        if not isinstance(item, Mapping):
            malformed_hour = True
            continue
        timestamp = _as_datetime(item.get("datetime"))
        if timestamp is None:
            malformed_hour = True
            continue
        local_time = timestamp.astimezone(tz)
        if local_time in expected:
            if local_time in candidates:
                malformed_hour = True
            candidates[local_time] = item

    if any(_has_rain_evidence(item) for item in candidates.values()):
        return {"state": "rain_expected", "window_end": window_end}

    # Hourly forecasts typically begin at the next whole hour; valid dry current weather covers this hour.
    if (
        first_hour not in candidates
        and valid_current
        and current_weather is not None
        and _is_finite_number(precip)
        and precip == 0
    ):
        candidates[first_hour] = current_weather

    if (
        expected
        and set(candidates) == expected
        and not malformed_hour
        and all(_has_interpretable_weather_code(item) for item in candidates.values())
    ):
        return {"state": "no_rain_expected", "window_end": window_end}

    return {"state": "unconfirmed", "window_end": window_end}
