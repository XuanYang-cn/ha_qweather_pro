"""Layer B1 tests: dual-scope regional warning aggregation and 24h timeline."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from homeassistant.config_entries import ConfigEntryState, SOURCE_RECONFIGURE
    from homeassistant.const import CONF_HOST
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.qweather_pro import QWeatherRuntimeData
    from custom_components.qweather_pro.api import QWeatherAPI
    from custom_components.qweather_pro.const import (
        CONF_API_KEY,
        CONF_DAILYSTEPS,
        CONF_ENABLE_REGIONAL_WARNING,
        CONF_HOURLYSTEPS,
        CONF_LOCATION_ID,
        CONF_UPDATE_INTERVAL,
        CONF_USE_TOKEN,
        CONF_WARNING_JURISDICTION,
        CONF_WARNING_POLL_INTERVAL,
        DOMAIN,
        SUBENTRY_TYPE_LOCATION,
    )
    from custom_components.qweather_pro.coordinator import QWeatherUpdateCoordinator
    from custom_components.qweather_pro.diagnostics import (
        TO_REDACT,
        async_get_config_entry_diagnostics,
    )
    from custom_components.qweather_pro.sensor import QWeatherSensor, SENSOR_DESCRIPTIONS
    from custom_components.qweather_pro.warning_aggregator import (
        WarningContractError,
        WarningJurisdiction,
        _identified_scope,
        alerts_for_configured_source,
        build_regional_warning_contract,
        resolve_jurisdiction_from_lookup,
    )
    from custom_components.qweather_pro.warning_timeline import WarningTimeline
    from custom_components.qweather_pro.weather import (
        HeFengWeather,
        QWEATHER_WEATHER_DESCRIPTION,
    )

    _HA_OK = True
except Exception:  # pragma: no cover
    _HA_OK = False

pytestmark = [
    pytest.mark.skipif(not _HA_OK, reason="requires homeassistant environment"),
    pytest.mark.usefixtures("enable_custom_integrations"),
]

UTC = timezone.utc
NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)

JURISDICTION = WarningJurisdiction(
    district_id="101990102",
    district_name="North District",
    city_id="101990100",
    city_name="Metro City",
    country="Testland",
    longitude="120.15",
    latitude="30.25",
)


def _alert(**overrides):
    base = {
        "id": "serial-999999",
        "eventType": {"code": "1001", "name": "High Wind"},
        "color": {"code": "yellow", "name": "Yellow"},
        "severity": "moderate",
        "issuedTime": "2026-08-16T10:00:00+00:00",
        "effectiveTime": "2026-08-16T10:00:00+00:00",
        "expireTime": "2026-08-16T18:00:00+00:00",
        "headline": "High Wind Yellow Warning",
        "description": "Strong gusts expected across the area.",
        "instruction": "Secure loose outdoor items.",
        "senderName": "Regional Meteorological Office",
    }
    base.update(overrides)
    return base


def test_optional_nullable_fields_accepted_as_none():
    """Absent or blank instruction, sender, effectiveTime, and expireTime yield None."""
    minimal = {
        "id": "serial-1001",
        "eventType": {"code": "1002", "name": "Thunderstorm"},
        "severity": "minor",
        "issuedTime": "2026-08-16T11:00:00+00:00",
        "headline": "Thunderstorm Blue Warning",
        "description": "Scattered lightning expected.",
        "instruction": "   ",
        "senderName": "",
    }
    contract = build_regional_warning_contract(
        JURISDICTION,
        city_alerts=[],
        district_alerts=[minimal],
        now=NOW,
    )
    assert contract["state"] == "active"
    assert len(contract["effective_warnings"]) == 1
    w = contract["effective_warnings"][0]
    assert w["level"] == "blue"
    assert w["instruction"] is None
    assert w["sender"] is None
    assert w["effective"] is None
    assert w["expires"] is None
    assert w["source_count"] == 1


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"eventType": None, "typeName": None, "type": None}, "missing_hazard_name"),
        ({"issuedTime": None}, "missing_issued_time"),
        ({"issuedTime": "2026-08-16T10:00:00"}, "invalid_issued_time"),
        ({"issuedTime": "not-a-time"}, "invalid_issued_time"),
        ({"headline": "   "}, "missing_title"),
        ({"description": ""}, "missing_text"),
        ({"color": None, "severity": None, "headline": "Weather Notice"}, "missing_level"),
        ({"effectiveTime": "2026-08-16 10:00:00"}, "invalid_effective_time"),
        ({"effectiveTime": 12345}, "invalid_effective_time"),
        ({"expireTime": "not-a-timestamp"}, "invalid_expire_time"),
        ({"expireTime": "2026-08-16T18:00:00"}, "invalid_expire_time"),
    ],
)
def test_missing_required_or_malformed_timestamps_raise_contract_error(
    overrides, expected_code
):
    with pytest.raises(WarningContractError) as exc_info:
        build_regional_warning_contract(
            JURISDICTION,
            city_alerts=[_alert(**overrides)],
            district_alerts=[],
            now=NOW,
        )
    assert exc_info.value.error_code == expected_code


def test_expired_and_cancelled_alerts_are_cleared():
    """Valid expireTime <= now, V1 messageType cancel dict, and string statuses clear alerts."""
    expired = _alert(
        eventType={"code": "1001", "name": "Wind"},
        expireTime="2026-08-16T12:00:00+00:00",
    )
    v1_cancelled_newer = _alert(
        eventType={"code": "1002", "name": "Rain"},
        issuedTime="2026-08-16T11:30:00+00:00",
        messageType={"code": "cancel", "name": "Cancel"},
        headline="Rain Advisory",
    )
    older_active_rain = _alert(
        eventType={"code": "1002", "name": "Rain"},
        issuedTime="2026-08-16T09:00:00+00:00",
    )
    string_cancelled = _alert(
        eventType={"code": "1003", "name": "Fog"},
        status="cancelled",
        headline="Fog Advisory",
    )
    contract = build_regional_warning_contract(
        JURISDICTION,
        city_alerts=[expired, older_active_rain, v1_cancelled_newer],
        district_alerts=[string_cancelled],
        now=NOW,
    )
    assert contract["state"] == "clear"
    assert contract["effective_warnings"] == []


def test_identified_scope_ignores_top_level_id_and_rejects_unmatched_before_city_fallback():
    """_identified_scope must never read record['id'] and must reject unmatched areas before city fallback."""
    # Top-level alert serial ID must never trigger 'other' or 'district'.
    untagged_with_serial_id = _alert(id="999888777666")
    assert _identified_scope(untagged_with_serial_id, JURISDICTION) is None

    # Nested area with unmatched ID + matching parent city must return 'other', NOT 'city'.
    foreign_district_by_id = _alert(
        id=JURISDICTION.district_id,  # top-level ID must be ignored
        area={
            "id": "101990199",
            "cityId": JURISDICTION.city_id,
            "adm2": JURISDICTION.city_name,
            "country": JURISDICTION.country,
        },
    )
    assert _identified_scope(foreign_district_by_id, JURISDICTION) == "other"

    # Nested area with unmatched name + matching parent city must return 'other', NOT 'city'.
    foreign_district_by_name = _alert(
        location={
            "name": "South District",
            "adm2": JURISDICTION.city_name,
            "country": JURISDICTION.country,
        }
    )
    assert _identified_scope(foreign_district_by_name, JURISDICTION) == "other"

    # Nested matching district and city resolve accurately.
    matched_district = _alert(
        location={"id": JURISDICTION.district_id, "adm2": JURISDICTION.city_name}
    )
    matched_city = _alert(
        administrativeArea={"cityId": JURISDICTION.city_id, "country": JURISDICTION.country}
    )
    assert _identified_scope(matched_district, JURISDICTION) == "district"
    assert _identified_scope(matched_city, JURISDICTION) == "city"

    # Foreign alerts are filtered out silently while scope mismatch raises.
    accepted = alerts_for_configured_source(
        [foreign_district_by_id, foreign_district_by_name, matched_city],
        JURISDICTION,
        "city",
    )
    assert len(accepted) == 1

    with pytest.raises(WarningContractError) as exc_info:
        alerts_for_configured_source([matched_district], JURISDICTION, "city")
    assert exc_info.value.error_code == "source_scope_mismatch"


def test_dual_scope_merge_severity_and_city_tie_breaker():
    """Higher severity wins per hazard_id; equal severity prefers city; source_count tracks coverage."""
    city_alerts = [
        _alert(
            eventType={"code": "1001", "name": "High Wind"},
            color={"code": "yellow"},
            senderName="Metro City Observatory",
            issuedTime="2026-08-16T09:00:00+00:00",
        ),
        _alert(
            eventType={"code": "1002", "name": "Heavy Rain"},
            color={"code": "orange"},
            senderName="Metro City Observatory",
            issuedTime="2026-08-16T10:00:00+00:00",
        ),
    ]
    district_alerts = [
        # Higher severity than city -> district wins for 1001
        _alert(
            eventType={"code": "1001", "name": "High Wind"},
            color={"code": "orange"},
            senderName="North District Observatory",
            issuedTime="2026-08-16T10:30:00+00:00",
        ),
        # Equal severity with city -> city wins tie for 1002
        _alert(
            eventType={"code": "1002", "name": "Heavy Rain"},
            color={"code": "orange"},
            senderName="North District Observatory",
            issuedTime="2026-08-16T11:00:00+00:00",
        ),
        # District-only hazard
        _alert(
            eventType={"code": "1003", "name": "Hail"},
            color={"code": "blue"},
            senderName="North District Observatory",
            issuedTime="2026-08-16T11:15:00+00:00",
        ),
    ]

    contract = build_regional_warning_contract(
        JURISDICTION,
        city_alerts=city_alerts,
        district_alerts=district_alerts,
        now=NOW,
    )
    assert contract["state"] == "active"
    assert contract["jurisdiction"] == "North District · Metro City · Testland"
    by_id = {w["hazard_id"]: w for w in contract["effective_warnings"]}

    assert by_id["1001"]["level"] == "orange"
    assert by_id["1001"]["source_level"] == "district"
    assert by_id["1001"]["source_count"] == 2

    assert by_id["1002"]["level"] == "orange"
    assert by_id["1002"]["source_level"] == "city"
    assert by_id["1002"]["source_count"] == 2

    assert by_id["1003"]["level"] == "blue"
    assert by_id["1003"]["source_level"] == "district"
    assert by_id["1003"]["source_count"] == 1

    assert contract["recent_changes"]["1001"] == "2026-08-16T10:30:00+00:00"
    assert contract["recent_changes"]["1002"] == "2026-08-16T11:00:00+00:00"
    assert contract["sources"]["city"]["state"] == "active"
    assert contract["sources"]["district"]["state"] == "active"


def test_warning_timeline_records_previous_level_and_sender_and_prunes_24h():
    """Timeline persists transitions, stores previous_level & previous_sender on upgrades/downgrades, and prunes >24h."""
    t0 = datetime(2026, 8, 15, 10, 0, tzinfo=UTC)
    timeline = WarningTimeline(JURISDICTION.jurisdiction_key)

    c0 = build_regional_warning_contract(
        JURISDICTION,
        city_alerts=[
            _alert(
                color={"code": "blue"},
                senderName="City Bureau A",
                issuedTime="2026-08-15T09:30:00+00:00",
                expireTime="2026-08-17T00:00:00+00:00",
            )
        ],
        district_alerts=[],
        now=t0,
    )
    assert timeline.observe(c0, t0) is True
    assert timeline.events[0]["action"] == "issued"
    assert "previous_level" not in timeline.events[0]

    # Upgrade blue -> orange with sender change
    t1 = t0 + timedelta(hours=2)
    c1 = build_regional_warning_contract(
        JURISDICTION,
        city_alerts=[
            _alert(
                color={"code": "orange"},
                senderName="City Bureau B",
                issuedTime="2026-08-15T11:30:00+00:00",
                expireTime="2026-08-17T00:00:00+00:00",
            )
        ],
        district_alerts=[],
        now=t1,
    )
    assert timeline.observe(c1, t1) is True
    upgrade_event = timeline.events[0]
    assert upgrade_event["action"] == "upgraded"
    assert upgrade_event["level"] == "orange"
    assert upgrade_event["previous_level"] == "blue"
    assert upgrade_event["previous_sender"] == "City Bureau A"

    # Content update at same level
    t2 = t1 + timedelta(hours=1)
    c2 = build_regional_warning_contract(
        JURISDICTION,
        city_alerts=[
            _alert(
                color={"code": "orange"},
                senderName="City Bureau B",
                description="Updated wind speed forecast.",
                issuedTime="2026-08-15T12:30:00+00:00",
                expireTime="2026-08-17T00:00:00+00:00",
            )
        ],
        district_alerts=[],
        now=t2,
    )
    assert timeline.observe(c2, t2) is True
    assert timeline.events[0]["action"] == "updated"

    # Downgrade orange -> yellow
    t3 = t2 + timedelta(hours=1)
    c3 = build_regional_warning_contract(
        JURISDICTION,
        city_alerts=[
            _alert(
                color={"code": "yellow"},
                senderName="City Bureau C",
                issuedTime="2026-08-15T13:30:00+00:00",
                expireTime="2026-08-17T00:00:00+00:00",
            )
        ],
        district_alerts=[],
        now=t3,
    )
    assert timeline.observe(c3, t3) is True
    downgrade_event = timeline.events[0]
    assert downgrade_event["action"] == "downgraded"
    assert downgrade_event["level"] == "yellow"
    assert downgrade_event["previous_level"] == "orange"
    assert downgrade_event["previous_sender"] == "City Bureau B"

    # Clear alert
    t4 = t3 + timedelta(hours=1)
    c4 = build_regional_warning_contract(
        JURISDICTION,
        city_alerts=[],
        district_alerts=[],
        now=t4,
    )
    assert timeline.observe(c4, t4) is True
    assert timeline.events[0]["action"] == "cleared"

    # Restore from storage after 25 hours from t0 -> t0 event pruned, later events retained
    stored = timeline.as_storage()
    t_restore = t0 + timedelta(hours=25)
    restored = WarningTimeline.from_storage(stored, JURISDICTION.jurisdiction_key, t_restore)
    actions = [ev["action"] for ev in restored.events]
    assert "issued" not in actions
    assert actions == ["cleared", "downgraded", "updated", "upgraded"]

    # Jurisdiction mismatch resets timeline cleanly
    reset = WarningTimeline.from_storage(stored, "other-district:other-city", t_restore)
    assert reset.events == []


def _make_base_api():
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
    api.get_hourly = AsyncMock(return_value={"metadata": {}, "hours": []})
    api.get_air_v1 = AsyncMock(
        return_value={"metadata": {}, "indexes": [{"aqi": 30, "category": "Good", "level": "1"}]}
    )
    api.get_minutely = AsyncMock(return_value={"code": "200", "summary": "", "minutely": []})
    api.get_indices = AsyncMock(return_value={"code": "200", "daily": []})
    api.city_lookup = AsyncMock(
        return_value={
            "code": "200",
            "location": [
                {
                    "id": JURISDICTION.city_id,
                    "name": JURISDICTION.city_name,
                    "lon": "120.20",
                    "lat": "30.30",
                    "adm1": "TestProvince",
                    "adm2": JURISDICTION.city_name,
                    "country": JURISDICTION.country,
                }
            ],
        }
    )
    return api


async def test_coordinator_dual_scope_fetch_cache_and_sanitized_contract_error(hass, caplog):
    """Dual-scope coordinator caches city lookup, exposes warning_contract, and isolates contract errors."""
    api = _make_base_api()
    city_alert = _alert(
        color={"code": "yellow"},
        senderName="Metro City Observatory",
        issuedTime="2026-08-16T09:00:00+00:00",
        expireTime="2099-08-16T18:00:00+00:00",
    )
    district_alert = _alert(
        color={"code": "orange"},
        senderName="North District Observatory",
        issuedTime="2026-08-16T10:00:00+00:00",
        expireTime="2099-08-16T18:00:00+00:00",
    )

    async def _warning_v1(lat, lon, lang):
        if (lon, lat) == ("120.2", "30.3"):
            return {"metadata": {}, "alerts": [city_alert]}
        return {"metadata": {}, "alerts": [district_alert]}

    api.get_warning_v1 = AsyncMock(side_effect=_warning_v1)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "private-test.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "North District",
                "unique_id": "qw_120.15_30.25",
                "data": {
                    CONF_LOCATION_ID: "120.15,30.25",
                    CONF_WARNING_JURISDICTION: JURISDICTION.as_dict(),
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, sub, api, "2.0.3")
    coord._store.async_save = AsyncMock()
    coord._warning_timeline_store.async_save = AsyncMock()

    await coord.async_refresh()
    assert coord.last_update_success is True
    assert api.city_lookup.call_count == 1
    assert api.get_warning_v1.call_count == 2
    coord._warning_timeline_store.async_save.assert_called_once()

    warning_sensor = QWeatherSensor(
        coord,
        sub.subentry_id,
        next(d for d in SENSOR_DESCRIPTIONS if d.key == "warning_info"),
    )
    aqi_sensor = QWeatherSensor(
        coord,
        sub.subentry_id,
        next(d for d in SENSOR_DESCRIPTIONS if d.key == "aqi"),
    )
    weather_entity = HeFengWeather(coord, sub.subentry_id, QWEATHER_WEATHER_DESCRIPTION)

    assert warning_sensor.available is True
    attrs = warning_sensor.extra_state_attributes
    assert attrs["warning_contract"]["state"] == "active"
    assert attrs["warning_contract"]["effective_warnings"][0]["level"] == "orange"
    assert attrs["warning_contract"]["effective_warnings"][0]["source_count"] == 2
    assert len(attrs["warning_contract"]["history"]) == 2
    assert len(attrs["warnings"]) == 1

    # Second refresh forces warning TTL expiry -> city_lookup stays cached, contract error isolates warning_info
    forced_stale_ts = time.time() - 1000
    coord._last_update_times["warning"] = forced_stale_ts
    api.get_warning_v1 = AsyncMock(
        return_value={
            "metadata": {},
            "alerts": [_alert(expireTime="malformed-time")],
        }
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.qweather_pro"):
        await coord.async_refresh()

    assert api.city_lookup.call_count == 1
    assert coord._last_update_times["warning"] == forced_stale_ts
    assert warning_sensor.available is False
    assert aqi_sensor.available is True
    assert weather_entity.available is True
    assert coord.data["warning"] == []
    assert coord.data["warning_contract"] is None
    assert "error_code=invalid_expire_time" in caplog.text
    for sensitive in (
        JURISDICTION.district_name,
        JURISDICTION.city_name,
        "120.15",
        "30.25",
        "private-test.qweatherapi.com",
    ):
        assert sensitive not in caplog.text


async def test_reconfigure_toggle_and_diagnostics_redaction(hass):
    """Reconfigure enables/disables dual-scope jurisdiction cleanly, and diagnostics redacts it."""
    assert CONF_WARNING_JURISDICTION in TO_REDACT
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: False, CONF_HOST: "mockhost.qweatherapi.com", CONF_API_KEY: "k"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "North District",
                "unique_id": "qw_120.15_30.25",
                "data": {CONF_LOCATION_ID: "120.15,30.25"},
            }
        ],
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]

    lookup_responses = [
        {
            "code": "200",
            "location": [
                {
                    "id": JURISDICTION.district_id,
                    "name": JURISDICTION.district_name,
                    "lon": "120.15",
                    "lat": "30.25",
                    "adm1": "TestProvince",
                    "adm2": JURISDICTION.city_name,
                    "country": JURISDICTION.country,
                }
            ],
        },
        {
            "code": "200",
            "location": [
                {
                    "id": JURISDICTION.city_id,
                    "name": JURISDICTION.city_name,
                    "lon": "120.20",
                    "lat": "30.30",
                    "adm1": "TestProvince",
                    "adm2": JURISDICTION.city_name,
                    "country": JURISDICTION.country,
                }
            ],
        },
    ]
    api = QWeatherAPI(MagicMock(), api_key="k")
    entry.runtime_data = SimpleNamespace(api=api, coordinators={})

    with patch.object(QWeatherAPI, "city_lookup", new=AsyncMock(side_effect=lookup_responses)):
        init = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "location"),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
        )
        res = await hass.config_entries.subentries.async_configure(
            init["flow_id"],
            {
                CONF_DAILYSTEPS: "7",
                CONF_HOURLYSTEPS: "24",
                CONF_ENABLE_REGIONAL_WARNING: True,
            },
        )
    assert res["type"] == "abort"
    assert res["reason"] == "reconfigure_successful"
    assert sub.data[CONF_WARNING_JURISDICTION]["city_id"] == JURISDICTION.city_id
    assert sub.data[CONF_WARNING_JURISDICTION]["city_longitude"] == "120.2"

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["subentries"][0]["data"][CONF_WARNING_JURISDICTION] == "**REDACTED**"

    # Turning toggle off removes stored jurisdiction cleanly
    init_off = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "location"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
    )
    res_off = await hass.config_entries.subentries.async_configure(
        init_off["flow_id"],
        {
            CONF_DAILYSTEPS: "7",
            CONF_HOURLYSTEPS: "24",
            CONF_ENABLE_REGIONAL_WARNING: False,
        },
    )
    assert res_off["type"] == "abort"
    assert CONF_WARNING_JURISDICTION not in sub.data


async def test_unconfigured_falls_back_to_layer_a_and_fetch_failure_isolates_warning(
    hass, caplog
):
    """Unconfigured subentry uses Layer A single-scope; dual-scope fetch error isolates warning_info."""
    api_single = _make_base_api()
    api_single.get_warning_v1 = AsyncMock(
        return_value={
            "metadata": {},
            "alerts": [
                {
                    "id": "a1",
                    "headline": "Single Scope Advisory",
                    "severity": "minor",
                }
            ],
        }
    )
    entry_single = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SingleCity",
                "unique_id": "qw_120.0_30.0",
                "data": {CONF_LOCATION_ID: "120.0,30.0"},
            }
        ],
    )
    entry_single.add_to_hass(hass)
    sub_single = entry_single.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord_single = QWeatherUpdateCoordinator(hass, entry_single, sub_single, api_single, "2.0.3")
    coord_single._store.async_save = AsyncMock()
    await coord_single.async_refresh()
    assert api_single.get_warning_v1.call_count == 1
    assert api_single.city_lookup.call_count == 0
    assert "warning_contract" not in coord_single.data
    sensor_single = QWeatherSensor(
        coord_single,
        sub_single.subentry_id,
        next(d for d in SENSOR_DESCRIPTIONS if d.key == "warning_info"),
    )
    assert "warning_contract" not in sensor_single.extra_state_attributes

    # Dual-scope with persisted timeline loaded across restart, followed by one source failing
    api_dual = _make_base_api()
    api_dual.get_warning_v1 = AsyncMock(
        side_effect=[
            {"metadata": {}, "alerts": []},
            {"code": "500", "http_status": 500},
        ]
    )
    entry_dual = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "private-dual.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "North District",
                "unique_id": "qw_120.15_30.25",
                "data": {
                    CONF_LOCATION_ID: "120.15,30.25",
                    CONF_WARNING_JURISDICTION: {
                        **JURISDICTION.as_dict(),
                        "city_longitude": "120.2",
                        "city_latitude": "30.3",
                    },
                },
            }
        ],
    )
    entry_dual.add_to_hass(hass)
    sub_dual = entry_dual.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord_dual = QWeatherUpdateCoordinator(hass, entry_dual, sub_dual, api_dual, "2.0.3")
    coord_dual._store.async_load = AsyncMock(return_value=None)
    coord_dual._store.async_save = AsyncMock()
    recent_time = datetime.now(UTC) - timedelta(hours=1)
    coord_dual._warning_timeline_store.async_load = AsyncMock(
        return_value={
            "jurisdiction": JURISDICTION.jurisdiction_key,
            "events": [
                {
                    "hazard_id": "1001",
                    "hazard_name": "High Wind",
                    "source_level": "city",
                    "action": "issued",
                    "level": "yellow",
                    "occurred_at": recent_time.isoformat(),
                    "warning": {"hazard_id": "1001", "level": "yellow"},
                }
            ],
            "source_snapshot": {},
        }
    )
    await coord_dual.async_load_cache()
    assert coord_dual._warning_timeline is not None
    assert len(coord_dual._warning_timeline.events) == 1

    with caplog.at_level(logging.WARNING, logger="custom_components.qweather_pro"):
        await coord_dual.async_refresh()

    assert api_dual.city_lookup.call_count == 0
    assert "warning" not in coord_dual._last_update_times
    assert "error_code=warning_fetch_failed" in caplog.text
    sensor_dual = QWeatherSensor(
        coord_dual,
        sub_dual.subentry_id,
        next(d for d in SENSOR_DESCRIPTIONS if d.key == "warning_info"),
    )
    assert sensor_dual.available is False
    assert coord_dual.is_dataset_available("now") is True


async def test_diagnostics_with_populated_runtime_data_redacts_location_and_warning_content(hass):
    """P0 #1: Populated runtime diagnostics uses a safe allowlist and leaks no location or warning text."""
    api = _make_base_api()
    api.get_air_v1 = AsyncMock(
        return_value={
            "metadata": {},
            "indexes": [{"aqi": 35, "category": "Good", "level": "1"}],
            "stations": [{"id": "ST1", "name": "SecretStationAlpha"}],
        }
    )
    secret_sender = "Unique Regional Observatory 777"
    secret_title = "Severe Cyclone Red Alert Title 888"
    secret_text = "Confidential detailed storm impact narrative 999."
    secret_instruction = "Stay indoors away from windows 666."
    district_alert = _alert(
        color={"code": "red"},
        senderName=secret_sender,
        headline=secret_title,
        description=secret_text,
        instruction=secret_instruction,
        issuedTime="2026-08-16T10:00:00+00:00",
        expireTime="2099-08-16T18:00:00+00:00",
    )
    api.get_warning_v1 = AsyncMock(
        return_value={"metadata": {}, "alerts": [district_alert]}
    )

    private_host = "private-diag-check.qweatherapi.com"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=private_host,
        unique_id=private_host,
        data={CONF_USE_TOKEN: True, CONF_HOST: private_host},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": JURISDICTION.district_name,
                "unique_id": "qw_120.15_30.25",
                "data": {
                    CONF_LOCATION_ID: "120.15,30.25",
                    CONF_WARNING_JURISDICTION: {
                        **JURISDICTION.as_dict(),
                        "city_longitude": "120.2",
                        "city_latitude": "30.3",
                    },
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, sub, api, "2.0.3.1")
    coord._store.async_save = AsyncMock()
    coord._warning_timeline_store.async_save = AsyncMock()
    entry.runtime_data = QWeatherRuntimeData(api=api, coordinators={sub.subentry_id: coord})

    await coord.async_refresh()
    assert coord.last_update_success is True
    assert coord.data["warning_contract"]["state"] == "active"

    diag = await async_get_config_entry_diagnostics(hass, entry)
    loc_summary = diag["locations"][sub.subentry_id]
    assert loc_summary["now"]["temp"] == 24.0
    assert loc_summary["now"]["condition"] == "sunny"
    assert loc_summary["aqi_value"] == 35
    assert loc_summary["aqi_level"] == "1"
    assert loc_summary["warning_count"] == 1
    assert loc_summary["warning_contract_state"] == "active"
    assert loc_summary["warning_error_code"] is None
    assert loc_summary["rain_guidance_state"] == "unconfirmed"
    assert loc_summary["dataset_availability"]["warning"] is True
    assert "now" in loc_summary["cache_freshness"]

    serialized = json.dumps(diag, ensure_ascii=False)
    for forbidden in (
        JURISDICTION.city_name,
        JURISDICTION.district_name,
        JURISDICTION.label,
        secret_sender,
        secret_title,
        secret_text,
        secret_instruction,
        "SecretStationAlpha",
        private_host,
        "120.15",
        "30.25",
        "120.2",
        "30.3",
    ):
        assert forbidden not in serialized

    # Contract error exposes safe error_code only, still leaking nothing sensitive
    coord._last_update_times["warning"] = time.time() - 1000
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}})
    await coord.async_refresh()
    diag_err = await async_get_config_entry_diagnostics(hass, entry)
    assert diag_err["locations"][sub.subentry_id]["warning_error_code"] == "invalid_alert_list"
    assert diag_err["locations"][sub.subentry_id]["dataset_availability"]["warning"] is False


async def test_regional_warning_missing_or_non_list_alerts_raises_unless_zero_result(hass):
    """P1 #1: Missing/non-list alerts raise invalid_alert_list; explicit zeroResult=True is []."""
    api = _make_base_api()
    active_alert = _alert(
        color={"code": "yellow"},
        issuedTime="2026-08-16T09:00:00+00:00",
        expireTime="2099-08-16T18:00:00+00:00",
    )
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": [active_alert]})

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "North District",
                "unique_id": "qw_120.15_30.25",
                "data": {
                    CONF_LOCATION_ID: "120.15,30.25",
                    CONF_WARNING_JURISDICTION: {
                        **JURISDICTION.as_dict(),
                        "city_longitude": "120.2",
                        "city_latitude": "30.3",
                    },
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, sub, api, "2.0.3.1")
    coord._store.async_save = AsyncMock()
    coord._warning_timeline_store.async_save = AsyncMock()

    await coord.async_refresh()
    assert len(coord.data["warning"]) == 1
    initial_events = list(coord._warning_timeline.events)
    assert all(ev["action"] == "issued" for ev in initial_events)

    # Missing 'alerts' without metadata.zeroResult=True -> fail closed, no false cleared event
    stale_ts = time.time() - 1000
    coord._last_update_times["warning"] = stale_ts
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}})
    await coord.async_refresh()
    assert coord._last_update_times["warning"] == stale_ts
    assert coord._last_warning_error_code == "invalid_alert_list"
    assert coord.is_dataset_available("warning") is False
    assert [ev["action"] for ev in coord._warning_timeline.events] == [
        ev["action"] for ev in initial_events
    ]

    # Non-list 'alerts' -> fail closed
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": "corrupted"})
    await coord.async_refresh()
    assert coord._last_update_times["warning"] == stale_ts
    assert coord._last_warning_error_code == "invalid_alert_list"

    # Explicit metadata.zeroResult=True with omitted alerts -> valid empty alert list
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {"zeroResult": True}})
    await coord.async_refresh()
    assert coord.is_dataset_available("warning") is True
    assert coord._last_warning_error_code is None
    assert coord.data["warning_contract"]["state"] == "clear"
    assert coord.data["warning"] == []
    assert any(ev["action"] == "cleared" for ev in coord._warning_timeline.events)


async def test_persisted_warning_cache_validates_mode_and_jurisdiction(hass):
    """P1 #2: Persisted warning cache is discarded when mode or jurisdiction does not match."""
    api = _make_base_api()
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": []})
    now_ts = time.time()

    regional_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "North District",
                "unique_id": "qw_120.15_30.25",
                "data": {
                    CONF_LOCATION_ID: "120.15,30.25",
                    CONF_WARNING_JURISDICTION: {
                        **JURISDICTION.as_dict(),
                        "city_longitude": "120.2",
                        "city_latitude": "30.3",
                    },
                },
            }
        ],
    )
    regional_entry.add_to_hass(hass)
    sub_reg = regional_entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord_reg = QWeatherUpdateCoordinator(hass, regional_entry, sub_reg, api, "2.0.3.1")
    coord_reg._warning_timeline_store.async_load = AsyncMock(return_value=None)
    coord_reg._warning_timeline_store.async_save = AsyncMock()
    saved_payloads: list[dict] = []
    coord_reg._store.async_save = AsyncMock(side_effect=lambda p: saved_payloads.append(p))

    # Mismatch: persisted single-mode cache loaded into regional coordinator
    coord_reg._store.async_load = AsyncMock(
        return_value={
            "warning_mode": "single",
            "warning_jurisdiction_key": None,
            "cache": {
                "daily": {"metadata": {}, "days": []},
                "warning": {"metadata": {}, "alerts": [{"headline": "Single Alert"}]},
            },
            "updated_at": {
                "daily": now_ts - 60,
                "warning": now_ts - 60,
            },
        }
    )
    await coord_reg.async_load_cache()
    assert coord_reg._cache_data["warning"] == {}
    assert "warning" not in coord_reg._last_update_times
    assert "warning" not in coord_reg._cache_meta
    assert coord_reg.is_dataset_available("daily") is True

    # First refresh fetches dual-scope warnings immediately and saves mode + jurisdiction key
    await coord_reg.async_refresh()
    assert api.get_warning_v1.call_count == 2
    assert saved_payloads[-1]["warning_mode"] == "regional"
    assert saved_payloads[-1]["warning_jurisdiction_key"] == JURISDICTION.jurisdiction_key

    # Mismatch: different jurisdiction key discards warning cache
    coord_other = QWeatherUpdateCoordinator(hass, regional_entry, sub_reg, api, "2.0.3.1")
    coord_other._warning_timeline_store.async_load = AsyncMock(return_value=None)
    coord_other._store.async_load = AsyncMock(
        return_value={
            "warning_mode": "regional",
            "warning_jurisdiction_key": "999999999:888888888",
            "cache": {
                "warning": {
                    "metadata": {},
                    "alerts": [],
                    "_regional_contract": {"state": "clear", "effective_warnings": []},
                }
            },
            "updated_at": {"warning": now_ts - 30},
        }
    )
    await coord_other.async_load_cache()
    assert coord_other._cache_data["warning"] == {}
    assert "warning" not in coord_other._last_update_times

    # Match: same mode and jurisdiction key keeps persisted warning cache
    coord_match = QWeatherUpdateCoordinator(hass, regional_entry, sub_reg, api, "2.0.3.1")
    coord_match._warning_timeline_store.async_load = AsyncMock(return_value=None)
    coord_match._store.async_load = AsyncMock(
        return_value={
            "warning_mode": "regional",
            "warning_jurisdiction_key": JURISDICTION.jurisdiction_key,
            "cache": {
                "warning": {
                    "metadata": {},
                    "alerts": [],
                    "_regional_contract": {
                        "state": "clear",
                        "effective_warnings": [],
                        "sources": {
                            "city": {"state": "clear", "warnings": []},
                            "district": {"state": "clear", "warnings": []},
                        },
                    },
                }
            },
            "updated_at": {"warning": now_ts - 30},
        }
    )
    await coord_match.async_load_cache()
    assert coord_match.is_dataset_available("warning") is True
    assert "warning" in coord_match._last_update_times


async def test_cached_dual_scope_contract_expires_warnings_between_warning_polls(hass):
    """P1 #3: Alert expiring between warning polls is pruned on an intervening now refresh."""
    api = _make_base_api()
    t0 = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
    t1 = datetime(2026, 8, 16, 12, 15, tzinfo=UTC)
    t2 = datetime(2026, 8, 16, 14, 5, tzinfo=UTC)

    city_yellow = _alert(
        color={"code": "yellow"},
        senderName="Metro City Observatory",
        headline="High Wind Yellow Warning",
        issuedTime="2026-08-16T09:00:00+00:00",
        expireTime="2026-08-16T14:00:00+00:00",
    )
    district_orange_short = _alert(
        color={"code": "orange"},
        senderName="North District Observatory",
        headline="High Wind Orange Warning",
        issuedTime="2026-08-16T10:00:00+00:00",
        expireTime="2026-08-16T12:10:00+00:00",
    )

    async def _warning_v1(lat, lon, lang):
        if (lon, lat) == ("120.2", "30.3"):
            return {"metadata": {}, "alerts": [city_yellow]}
        return {"metadata": {}, "alerts": [district_orange_short]}

    api.get_warning_v1 = AsyncMock(side_effect=_warning_v1)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "North District",
                "unique_id": "qw_120.15_30.25",
                "data": {
                    CONF_LOCATION_ID: "120.15,30.25",
                    CONF_UPDATE_INTERVAL: 15,
                    CONF_WARNING_POLL_INTERVAL: 180,  # 3h poll to keep cached contract across t1/t2
                    CONF_WARNING_JURISDICTION: {
                        **JURISDICTION.as_dict(),
                        "city_longitude": "120.2",
                        "city_latitude": "30.3",
                    },
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, sub, api, "2.0.3.1")
    coord._store.async_save = AsyncMock()
    coord._warning_timeline_store.async_save = AsyncMock()

    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=t0),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=t0.timestamp()),
    ):
        await coord.async_refresh()
    assert api.get_warning_v1.call_count == 2
    assert coord.data["warning"][0]["level"] == "orange"
    assert coord.data["warning"][0]["source_level"] == "district"
    assert coord.data["warning"][0]["source_count"] == 2

    # Intervening now refresh at t1 (12:15): district orange expired at 12:10, city yellow wins!
    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=t1),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=t1.timestamp()),
    ):
        await coord.async_refresh()
    assert api.get_warning_v1.call_count == 2  # warning was NOT re-polled
    assert coord.data["warning_contract"]["state"] == "active"
    assert len(coord.data["warning"]) == 1
    assert coord.data["warning"][0]["level"] == "yellow"
    assert coord.data["warning"][0]["source_level"] == "city"
    assert coord.data["warning"][0]["source_count"] == 1
    assert coord.data["warning_contract"]["sources"]["district"]["state"] == "clear"
    assert coord.data["warning_contract"]["sources"]["city"]["state"] == "active"

    # Intervening now refresh at t2 (14:05): city yellow also expired -> state flips to clear!
    with (
        patch("custom_components.qweather_pro.coordinator.dt_util.now", return_value=t2),
        patch("custom_components.qweather_pro.coordinator.time.time", return_value=t2.timestamp()),
    ):
        await coord.async_refresh()
    assert api.get_warning_v1.call_count == 2
    assert coord.data["warning_contract"]["state"] == "clear"
    assert coord.data["warning_contract"]["effective_warnings"] == []
    assert coord.data["warning"] == []


async def test_city_lookup_rejects_unmatched_candidates_without_fallback(hass):
    """P1 #4: Neither config flow nor coordinator falls back to candidates[0] on city lookup mismatch."""
    district_locs = [
        {
            "id": JURISDICTION.district_id,
            "name": JURISDICTION.district_name,
            "lon": "120.15",
            "lat": "30.25",
            "adm1": "TestProvince",
            "adm2": JURISDICTION.city_name,
            "country": JURISDICTION.country,
        }
    ]
    wrong_city_locs = [
        {
            "id": "101880100",
            "name": JURISDICTION.city_name,
            "lon": "110.00",
            "lat": "25.00",
            "adm1": "OtherProvince",  # adm1 mismatch!
            "adm2": JURISDICTION.city_name,
            "country": JURISDICTION.country,
        }
    ]
    assert resolve_jurisdiction_from_lookup("120.15,30.25", district_locs, wrong_city_locs) is None

    # Config flow fails closed with regional_warning_lookup_failed
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: False, CONF_HOST: "mockhost.qweatherapi.com", CONF_API_KEY: "k"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "North District",
                "unique_id": "qw_120.15_30.25",
                "data": {CONF_LOCATION_ID: "120.15,30.25"},
            }
        ],
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    api_cf = QWeatherAPI(MagicMock(), api_key="k")
    entry.runtime_data = SimpleNamespace(api=api_cf, coordinators={})

    with patch.object(
        QWeatherAPI,
        "city_lookup",
        new=AsyncMock(
            side_effect=[
                {"code": "200", "location": district_locs},
                {"code": "200", "location": wrong_city_locs},
            ]
        ),
    ):
        init = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "location"),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
        )
        res = await hass.config_entries.subentries.async_configure(
            init["flow_id"],
            {
                CONF_DAILYSTEPS: "7",
                CONF_HOURLYSTEPS: "24",
                CONF_ENABLE_REGIONAL_WARNING: True,
            },
        )
    assert res["type"] == "form"
    assert res["errors"] == {"base": "regional_warning_lookup_failed"}
    assert CONF_WARNING_JURISDICTION not in sub.data

    # Coordinator fails closed with WarningContractError(error_code="city_lookup_failed")
    api_coord = _make_base_api()
    api_coord.city_lookup = AsyncMock(
        return_value={
            "code": "200",
            "location": [
                {
                    "id": "999999999",  # does NOT match JURISDICTION.city_id
                    "name": "WrongCity",
                    "lon": "110.00",
                    "lat": "25.00",
                }
            ],
        }
    )
    api_coord.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": []})
    entry_coord = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "North District",
                "unique_id": "qw_120.15_30.25",
                "data": {
                    CONF_LOCATION_ID: "120.15,30.25",
                    CONF_WARNING_JURISDICTION: JURISDICTION.as_dict(),  # no cached city coords
                },
            }
        ],
    )
    entry_coord.add_to_hass(hass)
    sub_coord = entry_coord.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry_coord, sub_coord, api_coord, "2.0.3.1")
    coord._store.async_save = AsyncMock()
    coord._warning_timeline_store.async_save = AsyncMock()

    await coord.async_refresh()
    assert coord.is_dataset_available("warning") is False
    assert coord._last_warning_error_code == "city_lookup_failed"
    assert api_coord.get_warning_v1.call_count == 0


