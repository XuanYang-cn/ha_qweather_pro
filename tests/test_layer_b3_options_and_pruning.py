"""Layer B3 tests: per-dataset polling cadence, validity windows, and optional sensor pruning."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from homeassistant.config_entries import ConfigEntryState, SOURCE_RECONFIGURE
    from homeassistant.const import CONF_HOST
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.qweather_pro import _frontend_js_names
    from custom_components.qweather_pro.const import (
        CONF_AIR_POLL_INTERVAL,
        CONF_AIR_VALIDITY_MINUTES,
        CONF_API_KEY,
        CONF_CUSTOM_MORE_INFO,
        CONF_CUSTOM_UI,
        CONF_DAILYSTEPS,
        CONF_DAILY_POLL_INTERVAL,
        CONF_DATASET_VALIDITY_WINDOWS,
        CONF_ENABLE_CURRENT_HUMIDITY,
        CONF_ENABLE_CURRENT_TEMPERATURE,
        CONF_ENABLE_MINUTELY,
        CONF_ENABLE_WEATHER_SUMMARY,
        CONF_HOURLYSTEPS,
        CONF_LOCATION_ID,
        CONF_NOW_VALIDITY_MINUTES,
        CONF_UPDATE_INTERVAL,
        CONF_USE_TOKEN,
        CONF_WARNING_POLL_INTERVAL,
        CONF_WARNING_VALIDITY_MINUTES,
        DOMAIN,
        SUBENTRY_TYPE_LOCATION,
        location_options_data,
        resolve_dataset_ttl,
    )
    from custom_components.qweather_pro.coordinator import QWeatherUpdateCoordinator

    _HA_OK = True
except Exception:  # pragma: no cover
    _HA_OK = False

pytestmark = [
    pytest.mark.skipif(not _HA_OK, reason="requires homeassistant environment"),
    pytest.mark.usefixtures("enable_custom_integrations"),
]


def _make_healthy_api():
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
    api.get_forecast = AsyncMock(
        return_value={
            "metadata": {},
            "days": [
                {
                    "forecastStartTime": "2026-08-16T00:00:00+00:00",
                    "temperatureMax": {"value": 30},
                    "temperatureMin": {"value": 22},
                    "daytime": {"condition": {"text": "Clear", "code": "100"}},
                    "nighttime": {"condition": {"text": "Clear", "code": "150"}},
                },
                {
                    "forecastStartTime": "2026-08-17T00:00:00+00:00",
                    "temperatureMax": {"value": 29},
                    "temperatureMin": {"value": 21},
                    "daytime": {"condition": {"text": "Cloudy", "code": "101"}},
                    "nighttime": {"condition": {"text": "Cloudy", "code": "151"}},
                },
            ],
        }
    )
    api.get_hourly = AsyncMock(return_value={"metadata": {}, "hours": []})
    api.get_air_v1 = AsyncMock(
        return_value={"metadata": {}, "indexes": [{"aqi": 36, "category": "Good", "level": "1"}]}
    )
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": []})
    api.get_minutely = AsyncMock(
        return_value={"code": "200", "summary": "Dry", "minutely": []}
    )
    api.get_indices = AsyncMock(return_value={"code": "200", "daily": []})
    return api


def test_location_options_defaults_and_custom_ui_opt_in_only():
    """Defaults keep upstream compatibility while custom UI / more-info remain False."""
    defaults = location_options_data(True, {})
    assert defaults[CONF_CUSTOM_UI] is False
    assert defaults[CONF_CUSTOM_MORE_INFO] is False
    assert defaults[CONF_ENABLE_MINUTELY] is True
    assert defaults[CONF_ENABLE_WEATHER_SUMMARY] is True
    assert defaults[CONF_ENABLE_CURRENT_HUMIDITY] is True
    assert defaults[CONF_ENABLE_CURRENT_TEMPERATURE] is True
    assert _frontend_js_names([MagicMock(data=defaults)]) == []

    # Unspecified per-dataset poll intervals fall back to upstream TTLs
    assert resolve_dataset_ttl(defaults, "daily") == 7200
    assert resolve_dataset_ttl(defaults, "hourly") == 3600
    assert resolve_dataset_ttl(defaults, "air") == 3600
    assert resolve_dataset_ttl(defaults, "warning") == 300
    assert resolve_dataset_ttl(defaults, "minutely") == 900


async def test_per_dataset_polling_cadence_and_validity_overrides(hass):
    """Per-dataset poll interval overrides govern refresh cadence and validity floors."""
    api = _make_healthy_api()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": "qw_120.0_30.0",
                "data": {
                    CONF_LOCATION_ID: "120.0,30.0",
                    CONF_WARNING_POLL_INTERVAL: 30,  # 1800s instead of default 300s
                    CONF_AIR_POLL_INTERVAL: 90,      # 5400s -> auto floor 10800s
                    CONF_DAILY_POLL_INTERVAL: 360,   # 21600s
                    CONF_DATASET_VALIDITY_WINDOWS: {"warning": 5400},
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, sub, api, "2.0.3")
    coord._store.async_save = AsyncMock()

    assert coord._dataset_ttl("warning") == 1800
    assert coord._dataset_ttl("air") == 5400
    assert coord._dataset_ttl("daily") == 21600
    assert coord._dataset_ttl("hourly") == 3600  # upstream default preserved
    assert coord._dataset_validity_window("warning") == 5400
    assert coord._dataset_validity_window("daily") == 43200

    await coord.async_refresh()
    assert api.get_warning_v1.call_count == 1

    # 10 minutes later (> upstream 5m, < configured 30m): warning must NOT be re-polled
    coord._last_update_times["warning"] = time.time() - 600
    await coord.async_refresh()
    assert api.get_warning_v1.call_count == 1

    # 65 minutes later (> 2× 30m even during night slowdown): warning IS re-polled
    coord._last_update_times["warning"] = time.time() - 3900
    await coord.async_refresh()
    assert api.get_warning_v1.call_count == 2


async def test_optional_sensor_pruning_lifecycle_removes_and_recreates_entities(hass):
    """Disabling weather_summary/current_humidity/current_temperature removes them from Entity Registry."""
    api = _make_healthy_api()
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=1,
        data={CONF_USE_TOKEN: False, CONF_HOST: "mockhost.qweatherapi.com", CONF_API_KEY: "k"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": "qw_120.0_30.0",
                "data": {
                    CONF_LOCATION_ID: "120.0,30.0",
                    CONF_DAILYSTEPS: "7",
                    CONF_HOURLYSTEPS: "24",
                    CONF_CUSTOM_UI: False,
                    CONF_CUSTOM_MORE_INFO: False,
                    CONF_ENABLE_MINUTELY: False,
                    CONF_ENABLE_WEATHER_SUMMARY: True,
                    CONF_ENABLE_CURRENT_HUMIDITY: True,
                    CONF_ENABLE_CURRENT_TEMPERATURE: True,
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    prunable_keys = ("weather_summary", "current_humidity", "current_temperature")
    core_keys = ("aqi", "warning_info", "daily_rain_guidance")

    with (
        patch("custom_components.qweather_pro.QWeatherAPI", return_value=api),
        patch.object(QWeatherUpdateCoordinator, "async_load_cache", new=AsyncMock()),
        patch.object(QWeatherUpdateCoordinator, "async_save_cache", new=AsyncMock()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

        ent_reg = er.async_get(hass)
        for key in (*prunable_keys, *core_keys):
            assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{sub.subentry_id}_{key}") is not None
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{sub.subentry_id}_precipitation_summary") is None

        # Disable all three optional sensors via subentry reconfigure
        init = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "location"),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
        )
        res = await hass.config_entries.subentries.async_configure(
            init["flow_id"],
            {
                CONF_DAILYSTEPS: "7",
                CONF_HOURLYSTEPS: "24",
                CONF_CUSTOM_UI: False,
                CONF_CUSTOM_MORE_INFO: False,
                CONF_ENABLE_MINUTELY: False,
                CONF_ENABLE_WEATHER_SUMMARY: False,
                CONF_ENABLE_CURRENT_HUMIDITY: False,
                CONF_ENABLE_CURRENT_TEMPERATURE: False,
            },
        )
        assert res["type"] == "abort"
        assert res["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()

        # Optional sensors removed cleanly from Entity Registry; core entities remain healthy
        for key in prunable_keys:
            assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{sub.subentry_id}_{key}") is None
        for key in core_keys:
            eid = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{sub.subentry_id}_{key}")
            assert eid is not None
            assert hass.states.get(eid) is not None
        assert ent_reg.async_get_entity_id("weather", DOMAIN, f"{sub.subentry_id}_weather") is not None

        # Re-enable current_temperature only -> cleanly recreated
        init2 = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "location"),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
        )
        res2 = await hass.config_entries.subentries.async_configure(
            init2["flow_id"],
            {
                CONF_DAILYSTEPS: "7",
                CONF_HOURLYSTEPS: "24",
                CONF_CUSTOM_UI: False,
                CONF_CUSTOM_MORE_INFO: False,
                CONF_ENABLE_MINUTELY: False,
                CONF_ENABLE_WEATHER_SUMMARY: False,
                CONF_ENABLE_CURRENT_HUMIDITY: False,
                CONF_ENABLE_CURRENT_TEMPERATURE: True,
            },
        )
        assert res2["type"] == "abort"
        await hass.async_block_till_done()

        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{sub.subentry_id}_current_temperature") is not None
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{sub.subentry_id}_weather_summary") is None
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{sub.subentry_id}_current_humidity") is None


async def test_reconfigure_exposes_configures_and_preserves_validity_windows(hass):
    """P1 #7: Per-dataset validity windows are editable in reconfigure UI and preserved across edits."""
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
    entry.mock_state(hass, ConfigEntryState.LOADED)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]

    # Step 1: Open reconfigure form and verify validity window fields are exposed
    init1 = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "location"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
    )
    schema_keys1 = {str(k): k for k in init1["data_schema"].schema}
    assert CONF_NOW_VALIDITY_MINUTES in schema_keys1
    assert CONF_WARNING_VALIDITY_MINUTES in schema_keys1
    assert CONF_AIR_VALIDITY_MINUTES in schema_keys1

    # Configure warning (90m -> 5400s) and air (240m -> 14400s) validity windows
    res1 = await hass.config_entries.subentries.async_configure(
        init1["flow_id"],
        {
            CONF_UPDATE_INTERVAL: 15,
            CONF_DAILYSTEPS: "7",
            CONF_HOURLYSTEPS: "24",
            CONF_CUSTOM_UI: False,
            CONF_CUSTOM_MORE_INFO: False,
            CONF_ENABLE_MINUTELY: True,
            CONF_WARNING_VALIDITY_MINUTES: 90,
            CONF_AIR_VALIDITY_MINUTES: 240,
        },
    )
    assert res1["type"] == "abort"
    assert res1["reason"] == "reconfigure_successful"
    assert sub.data[CONF_DATASET_VALIDITY_WINDOWS] == {"warning": 5400, "air": 14400}
    assert CONF_WARNING_VALIDITY_MINUTES not in sub.data
    assert CONF_AIR_VALIDITY_MINUTES not in sub.data

    # Step 2: Re-open form -> existing validity windows are shown via suggested_value
    init2 = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "location"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
    )
    schema_keys2 = {str(k): k for k in init2["data_schema"].schema}
    assert schema_keys2[CONF_WARNING_VALIDITY_MINUTES].description == {"suggested_value": 90}
    assert schema_keys2[CONF_AIR_VALIDITY_MINUTES].description == {"suggested_value": 240}
    assert schema_keys2[CONF_NOW_VALIDITY_MINUTES].description is None

    # Submit an unrelated change without passing validity fields -> existing windows preserved
    res2 = await hass.config_entries.subentries.async_configure(
        init2["flow_id"],
        {
            CONF_UPDATE_INTERVAL: 30,
            CONF_DAILYSTEPS: "10",
            CONF_HOURLYSTEPS: "72",
            CONF_CUSTOM_UI: False,
            CONF_CUSTOM_MORE_INFO: False,
            CONF_ENABLE_MINUTELY: True,
        },
    )
    assert res2["type"] == "abort"
    assert sub.data[CONF_DAILYSTEPS] == "10"
    assert sub.data[CONF_DATASET_VALIDITY_WINDOWS] == {"warning": 5400, "air": 14400}

    # Step 3: Update only warning validity window -> air remains preserved
    init3 = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "location"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
    )
    res3 = await hass.config_entries.subentries.async_configure(
        init3["flow_id"],
        {
            CONF_UPDATE_INTERVAL: 30,
            CONF_DAILYSTEPS: "10",
            CONF_HOURLYSTEPS: "72",
            CONF_CUSTOM_UI: False,
            CONF_CUSTOM_MORE_INFO: False,
            CONF_ENABLE_MINUTELY: True,
            CONF_WARNING_VALIDITY_MINUTES: 45,
        },
    )
    assert res3["type"] == "abort"
    assert sub.data[CONF_DATASET_VALIDITY_WINDOWS] == {"warning": 2700, "air": 14400}


async def test_earliest_due_scheduling_wakes_for_shorter_dataset_skips_now_and_respects_floors(hass):
    """P1 #8: Global 60m + warning 10m wakes in 10m, skips now, and respects API-KEY 100m floor + night 2x."""
    day_t0 = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
    day_t1 = day_t0 + timedelta(minutes=10)
    day_t2 = day_t0 + timedelta(minutes=55)
    night_t0 = datetime(2026, 8, 17, 2, 0, tzinfo=timezone.utc)
    night_t1 = night_t0 + timedelta(minutes=10)

    api = _make_healthy_api()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": "qw_120.0_30.0",
                "data": {
                    CONF_LOCATION_ID: "120.0,30.0",
                    CONF_UPDATE_INTERVAL: 60,        # global 60m
                    CONF_WARNING_POLL_INTERVAL: 10,  # warning 10m
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]

    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=day_t0),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=day_t0.timestamp()),
    ):
        coord = QWeatherUpdateCoordinator(hass, entry, sub, api, "2.0.3.1")
        coord._store.async_save = AsyncMock()
        assert coord.update_interval == timedelta(minutes=10)

        await coord.async_refresh()
        assert coord.update_interval == timedelta(minutes=10)
        assert api.get_weather_now.call_count == 1
        assert api.get_warning_v1.call_count == 1

    # 10 minutes later: warning IS due, now is NOT due -> fetches warning without redundantly fetching now!
    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=day_t1),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=day_t1.timestamp()),
    ):
        await coord.async_refresh()
        assert api.get_warning_v1.call_count == 2
        assert api.get_weather_now.call_count == 1
        assert coord.update_interval == timedelta(minutes=10)

    # At 55m (warning refreshed at 55m -> next warning due at 65m, while now is due at 60m -> next wake = 5m!)
    coord._last_update_times["warning"] = day_t2.timestamp() - 600
    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=day_t2),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=day_t2.timestamp()),
    ):
        await coord.async_refresh()
        assert api.get_warning_v1.call_count == 3
        assert api.get_weather_now.call_count == 1
        assert coord.update_interval == timedelta(minutes=5)

    # Nighttime (02:00): warning 10m doubles to 20m -> next wake = 20m, and 10m later warning is NOT due
    api_night = _make_healthy_api()
    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=night_t0),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=night_t0.timestamp()),
    ):
        coord_night = QWeatherUpdateCoordinator(hass, entry, sub, api_night, "2.0.3.1")
        coord_night._store.async_save = AsyncMock()
        assert coord_night.update_interval == timedelta(minutes=20)
        await coord_night.async_refresh()
        assert coord_night.update_interval == timedelta(minutes=20)
        assert api_night.get_warning_v1.call_count == 1

    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=night_t1),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=night_t1.timestamp()),
    ):
        assert coord_night._should_update("warning", coord_night._dataset_ttl("warning")) is False

    # API-KEY mode (use_token=False): 100m floor overrides shorter warning_poll_interval=10
    api_key_api = _make_healthy_api()
    api_key_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: False, CONF_HOST: "mockhost.qweatherapi.com", CONF_API_KEY: "k"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": "qw_120.0_30.0",
                "data": {
                    CONF_LOCATION_ID: "120.0,30.0",
                    CONF_UPDATE_INTERVAL: 15,
                    CONF_WARNING_POLL_INTERVAL: 10,
                },
            }
        ],
    )
    api_key_entry.add_to_hass(hass)
    sub_key = api_key_entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=day_t0),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=day_t0.timestamp()),
    ):
        coord_key = QWeatherUpdateCoordinator(hass, api_key_entry, sub_key, api_key_api, "2.0.3.1")
        coord_key._store.async_save = AsyncMock()
        assert coord_key.update_interval == timedelta(minutes=100)
        await coord_key.async_refresh()
        assert coord_key.update_interval == timedelta(minutes=100)

    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=day_t1),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=day_t1.timestamp()),
    ):
        assert coord_key._should_update("warning", coord_key._dataset_ttl("warning")) is False

