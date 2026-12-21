"""Layer B2 tests: conservative same-local-day rain guidance and sensor behavior."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from homeassistant.const import CONF_HOST
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.qweather_pro.const import (
        CONF_LOCATION_ID,
        CONF_USE_TOKEN,
        DOMAIN,
        SUBENTRY_TYPE_LOCATION,
    )
    from custom_components.qweather_pro.coordinator import QWeatherUpdateCoordinator
    from custom_components.qweather_pro.rain_guidance import daily_rain_guidance
    from custom_components.qweather_pro.sensor import (
        ALL_SENSOR_DESCRIPTIONS,
        QWeatherSensor,
    )

    _HA_OK = True
except Exception:  # pragma: no cover
    _HA_OK = False

pytestmark = [
    pytest.mark.skipif(not _HA_OK, reason="requires homeassistant environment"),
    pytest.mark.usefixtures("enable_custom_integrations"),
]

LOCAL_TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 8, 16, 20, 15, tzinfo=LOCAL_TZ)


def _dry_hour(hour: int, **overrides):
    dt_utc = datetime(2026, 8, 16, hour, 0, tzinfo=LOCAL_TZ).astimezone(timezone.utc)
    item = {
        "datetime": dt_utc.isoformat(),
        "precipitation_probability": 10,
        "native_precipitation": 0.0,
        "condition": "partlycloudy",
        "icon": "101",
    }
    item.update(overrides)
    return item


def _dry_now(**overrides):
    now_data = {
        "precip": 0.0,
        "condition": "sunny",
        "icon": "100",
    }
    now_data.update(overrides)
    return now_data


def test_current_weather_rain_requires_hourly_availability_and_full_coverage():
    """P1 #5: Rainy current weather still returns unconfirmed if hourly is unavailable or incomplete."""
    # Hourly unavailable -> always unconfirmed even with rainy current weather
    assert (
        daily_rain_guidance(
            [],
            hourly_available=False,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(precip=0.4),
            current_available=True,
        )["state"]
        == "unconfirmed"
    )
    assert (
        daily_rain_guidance(
            [],
            hourly_available=False,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(icon="305", condition="cloudy"),
            current_available=True,
        )["state"]
        == "unconfirmed"
    )

    # Missing remaining hour bucket (22:00) -> unconfirmed even if now is rainy
    assert (
        daily_rain_guidance(
            [_dry_hour(21), _dry_hour(23)],
            hourly_available=True,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(precip=0.4),
            current_available=True,
        )["state"]
        == "unconfirmed"
    )

    # Once hourly is available with complete remaining coverage, rainy current weather reports rain_expected
    hourly = [_dry_hour(21), _dry_hour(22), _dry_hour(23)]
    by_precip = daily_rain_guidance(
        hourly,
        hourly_available=True,
        now=NOW,
        local_time_zone=LOCAL_TZ,
        current_weather=_dry_now(precip=0.4),
        current_available=True,
    )
    assert by_precip["state"] == "rain_expected"
    assert by_precip["window_end"] == "2026-08-16T23:59:59.999999+08:00"

    by_icon = daily_rain_guidance(
        hourly,
        hourly_available=True,
        now=NOW,
        local_time_zone=LOCAL_TZ,
        current_weather=_dry_now(icon="305", condition="cloudy"),
        current_available=True,
    )
    assert by_icon["state"] == "rain_expected"

    by_condition = daily_rain_guidance(
        hourly,
        hourly_available=True,
        now=NOW,
        local_time_zone=LOCAL_TZ,
        current_weather=_dry_now(icon="100", condition="lightning-rainy"),
        current_available=True,
    )
    assert by_condition["state"] == "rain_expected"


@pytest.mark.parametrize(
    "rainy_overrides",
    [
        {"precipitation_probability": 30},
        {"native_precipitation": 0.1},
        {"icon": "306"},
        {"condition": "pouring"},
    ],
)
def test_remaining_same_day_hour_rain_evidence_triggers_rain_expected(rainy_overrides):
    """Any remaining same-day hour with prob >= 30%, precip > 0, or rain code triggers rain_expected."""
    hourly = [_dry_hour(21), _dry_hour(22, **rainy_overrides), _dry_hour(23)]
    result = daily_rain_guidance(
        hourly,
        hourly_available=True,
        now=NOW,
        local_time_zone=LOCAL_TZ,
        current_weather=_dry_now(),
        current_available=True,
    )
    assert result["state"] == "rain_expected"


def test_no_rain_expected_requires_complete_interpretable_coverage():
    """Dry current hour + complete interpretable remaining hours -> no_rain_expected."""
    # Next-hour forecast (21, 22, 23) + dry current observation covering 20:00
    hourly = [_dry_hour(21), _dry_hour(22), _dry_hour(23)]
    result = daily_rain_guidance(
        hourly,
        hourly_available=True,
        now=NOW,
        local_time_zone=LOCAL_TZ,
        current_weather=_dry_now(),
        current_available=True,
    )
    assert result["state"] == "no_rain_expected"
    assert result["window_end"] == "2026-08-16T23:59:59.999999+08:00"

    # Full hourly coverage including 20:00 with unavailable current_weather -> unconfirmed (P1 #5)
    full_hourly = [_dry_hour(20), _dry_hour(21), _dry_hour(22), _dry_hour(23)]
    result_no_now = daily_rain_guidance(
        full_hourly,
        hourly_available=True,
        now=NOW,
        local_time_zone=LOCAL_TZ,
        current_weather={},
        current_available=False,
    )
    assert result_no_now["state"] == "unconfirmed"

    # Full hourly coverage + available dry current_weather -> no_rain_expected
    result_full = daily_rain_guidance(
        full_hourly,
        hourly_available=True,
        now=NOW,
        local_time_zone=LOCAL_TZ,
        current_weather=_dry_now(),
        current_available=True,
    )
    assert result_full["state"] == "no_rain_expected"


def test_conservative_unconfirmed_on_gaps_malformed_unknown_codes_or_unavailability():
    """Any gap, unavailable hourly, unknown icon '999', malformed timestamp, or duplicate yields unconfirmed."""
    # Missing 22:00 bucket
    assert (
        daily_rain_guidance(
            [_dry_hour(21), _dry_hour(23)],
            hourly_available=True,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(),
            current_available=True,
        )["state"]
        == "unconfirmed"
    )

    # Hourly starts at next hour, but current observation is unavailable
    assert (
        daily_rain_guidance(
            [_dry_hour(21), _dry_hour(22), _dry_hour(23)],
            hourly_available=True,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather={},
            current_available=False,
        )["state"]
        == "unconfirmed"
    )

    # Uninterpretable weather code "999"
    assert (
        daily_rain_guidance(
            [_dry_hour(21, icon="999"), _dry_hour(22), _dry_hour(23)],
            hourly_available=True,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(),
            current_available=True,
        )["state"]
        == "unconfirmed"
    )

    # Malformed timestamp entry present in hourly payload
    assert (
        daily_rain_guidance(
            [_dry_hour(21), _dry_hour(22), _dry_hour(23), {"datetime": "bad-ts", "icon": "100"}],
            hourly_available=True,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(),
            current_available=True,
        )["state"]
        == "unconfirmed"
    )

    # Hourly unavailable -> unconfirmed
    assert (
        daily_rain_guidance(
            [_dry_hour(20), _dry_hour(21), _dry_hour(22), _dry_hour(23)],
            hourly_available=False,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(),
            current_available=True,
        )["state"]
        == "unconfirmed"
    )

    # Missing now.precip causes current-hour fallback to return unconfirmed
    assert (
        daily_rain_guidance(
            [_dry_hour(21), _dry_hour(22), _dry_hour(23)],
            hourly_available=True,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(precip=None),
            current_available=True,
        )["state"]
        == "unconfirmed"
    )

    # Unavailable now returns unconfirmed even when hourly has full coverage with rain evidence
    assert (
        daily_rain_guidance(
            [_dry_hour(20), _dry_hour(21, precipitation_probability=80), _dry_hour(22), _dry_hour(23)],
            hourly_available=True,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather={},
            current_available=False,
        )["state"]
        == "unconfirmed"
    )

    # Tomorrow rain does not affect today's guidance
    tomorrow_rain = {
        "datetime": datetime(2026, 8, 17, 1, 0, tzinfo=LOCAL_TZ).astimezone(timezone.utc).isoformat(),
        "precipitation_probability": 90,
        "native_precipitation": 12.0,
        "condition": "pouring",
        "icon": "310",
    }
    assert (
        daily_rain_guidance(
            [_dry_hour(21), _dry_hour(22), _dry_hour(23), tomorrow_rain],
            hourly_available=True,
            now=NOW,
            local_time_zone=LOCAL_TZ,
            current_weather=_dry_now(),
            current_available=True,
        )["state"]
        == "no_rain_expected"
    )


async def test_daily_rain_guidance_sensor_stays_available_with_unconfirmed_when_hourly_fails(
    hass,
):
    """daily_rain_guidance remains available=True and degrades explicitly to 'unconfirmed' on hourly failure."""
    api = MagicMock()
    api.get_weather_now = AsyncMock(
        return_value={
            "metadata": {},
            "condition": {"text": "Clear", "code": "100"},
            "temperature": {"value": 24},
            "humidity": 0.5,
            "precipitation": {"amount": {"value": 0}},
        }
    )
    api.get_forecast = AsyncMock(return_value={"metadata": {}, "days": []})
    api.get_hourly = AsyncMock(return_value={"code": "500", "http_status": 500})
    api.get_air_v1 = AsyncMock(return_value={"metadata": {}, "indexes": []})
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": []})
    api.get_minutely = AsyncMock(return_value={"code": "200", "summary": "", "minutely": []})
    api.get_indices = AsyncMock(return_value={"code": "200", "daily": []})

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": "qw_120.0_30.0",
                "data": {CONF_LOCATION_ID: "120.0,30.0"},
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, sub, api, "2.0.3")
    coord._store.async_save = AsyncMock()

    await coord.async_refresh()
    assert coord.last_update_success is True

    rain_desc = next(d for d in ALL_SENSOR_DESCRIPTIONS if d.key == "daily_rain_guidance")
    sensor = QWeatherSensor(coord, sub.subentry_id, rain_desc)

    assert sensor.available is True
    assert sensor.native_value == "unconfirmed"
    attrs = sensor.extra_state_attributes
    assert attrs["state"] == "unconfirmed"
    assert isinstance(attrs["window_end"], str) and "23:59:59" in attrs["window_end"]

    # When current weather turns rainy while hourly is STILL unavailable, sensor remains unconfirmed (P1 #5)
    api.get_weather_now = AsyncMock(
        return_value={
            "metadata": {},
            "condition": {"text": "Light Rain", "code": "305"},
            "temperature": {"value": 21},
            "humidity": 0.85,
            "precipitation": {"amount": {"value": 1.2}},
        }
    )
    coord._last_update_times["now"] = time.time() - 100000
    coord._last_update_times["hourly"] = time.time() - 100000
    await coord.async_refresh()
    assert sensor.available is True
    assert sensor.native_value == "unconfirmed"
    assert sensor.extra_state_attributes["state"] == "unconfirmed"

    # Once hourly recovers with complete remaining coverage for today, rainy now reports rain_expected
    raw_hours = [
        {
            "forecastTime": datetime(2026, 8, 16, h, 0, tzinfo=LOCAL_TZ)
            .astimezone(timezone.utc)
            .isoformat(),
            "condition": {"text": "Cloudy", "code": "101"},
            "temperature": {"value": 22},
            "humidity": 0.6,
            "precipitation": {"amount": {"value": 0}, "probability": 0.1},
        }
        for h in (21, 22, 23)
    ]
    api.get_hourly = AsyncMock(return_value={"metadata": {}, "hours": raw_hours})
    coord._last_update_times["hourly"] = time.time() - 100000
    with patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=NOW):
        await coord.async_refresh()
        assert sensor.available is True
        assert sensor.native_value == "rain_expected"
        assert sensor.extra_state_attributes["state"] == "rain_expected"


async def test_missing_now_precipitation_never_defaults_to_dry_for_rain_guidance(hass):
    """P1 #6: Missing live now.precipitation returns unconfirmed even if daily has 0mm fallback."""
    api = MagicMock()
    # Live observation omits 'precipitation' completely
    api.get_weather_now = AsyncMock(
        return_value={
            "metadata": {},
            "condition": {"text": "Clear", "code": "100"},
            "temperature": {"value": 24},
            "humidity": 0.5,
        }
    )
    # Daily forecast has 0mm precipitation for both daytime and nighttime
    api.get_forecast = AsyncMock(
        return_value={
            "metadata": {},
            "days": [
                {
                    "forecastStartTime": "2026-08-16T00:00:00+00:00",
                    "daytime": {
                        "condition": {"text": "Clear", "code": "100"},
                        "precipitation": {"amount": {"value": 0}, "probability": 0.0},
                    },
                    "nighttime": {
                        "condition": {"text": "Clear", "code": "150"},
                        "precipitation": {"amount": {"value": 0}, "probability": 0.0},
                    },
                }
            ],
        }
    )
    # Hourly starts at next whole hour (21, 22, 23), so current hour (20:00) needs live now precip
    api.get_hourly = AsyncMock(
        return_value={
            "metadata": {},
            "hours": [
                {
                    "forecastTime": datetime(2026, 8, 16, h, 0, tzinfo=LOCAL_TZ)
                    .astimezone(timezone.utc)
                    .isoformat(),
                    "condition": {"text": "Clear", "code": "100"},
                    "temperature": {"value": 23},
                    "humidity": 0.5,
                    "precipitation": {"amount": {"value": 0}, "probability": 0.05},
                }
                for h in (21, 22, 23)
            ],
        }
    )
    api.get_air_v1 = AsyncMock(return_value={"metadata": {}, "indexes": []})
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": []})
    api.get_minutely = AsyncMock(return_value={"code": "200", "summary": "", "minutely": []})
    api.get_indices = AsyncMock(return_value={"code": "200", "daily": []})

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": "qw_120.0_30.0",
                "data": {CONF_LOCATION_ID: "120.0,30.0"},
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, sub, api, "2.0.3.1")
    coord._store.async_save = AsyncMock()

    with patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=NOW):
        await coord.async_refresh()
        assert coord.data["daily_rain_guidance"]["state"] == "unconfirmed"
        rain_desc = next(d for d in ALL_SENSOR_DESCRIPTIONS if d.key == "daily_rain_guidance")
        sensor = QWeatherSensor(coord, sub.subentry_id, rain_desc)
        assert sensor.native_value == "unconfirmed"

