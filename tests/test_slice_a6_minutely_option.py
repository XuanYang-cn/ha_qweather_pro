"""Slice A6 单测：按位置开关分钟级降水轮询、跳过接口请求与 Entity Registry 生命周期清理。"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from homeassistant.config_entries import SOURCE_RECONFIGURE
    from homeassistant.const import CONF_HOST
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.qweather_pro.api import QWeatherAPI
    from custom_components.qweather_pro.const import (
        CONF_API_KEY,
        CONF_CUSTOM_MORE_INFO,
        CONF_CUSTOM_UI,
        CONF_DAILYSTEPS,
        CONF_ENABLE_MINUTELY,
        CONF_HOURLYSTEPS,
        CONF_LOCATION_ID,
        CONF_USE_TOKEN,
        DOMAIN,
        SUBENTRY_TYPE_LOCATION,
    )
    from custom_components.qweather_pro.coordinator import QWeatherUpdateCoordinator

    _HA_OK = True
except Exception:  # pragma: no cover - 本地缺依赖时跳过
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
            "condition": {"text": "晴", "code": "100"},
            "temperature": {"value": 25},
            "humidity": 0.5,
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
                    "daytime": {"condition": {"text": "晴", "code": "100"}},
                    "nighttime": {"condition": {"text": "晴", "code": "150"}},
                },
                {
                    "forecastStartTime": "2026-08-17T00:00:00+00:00",
                    "temperatureMax": {"value": 28},
                    "temperatureMin": {"value": 20},
                    "daytime": {"condition": {"text": "多云", "code": "101"}},
                    "nighttime": {"condition": {"text": "多云", "code": "151"}},
                },
            ],
        }
    )
    api.get_hourly = AsyncMock(return_value={"metadata": {}, "hours": []})
    api.get_air_v1 = AsyncMock(
        return_value={"metadata": {}, "indexes": [{"aqi": 42, "category": "Good", "level": "1"}]}
    )
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": []})
    api.get_minutely = AsyncMock(
        return_value={"code": "200", "summary": "No rain in 2 hours", "minutely": []}
    )
    api.get_indices = AsyncMock(return_value={"code": "200", "daily": []})
    return api


async def test_minutely_disabled_skips_api_polling_and_clears_cached_data(hass):
    """关闭 enable_minutely 后跳过 get_minutely 调用且不保留历史分钟降水摘要."""
    api = _make_healthy_api()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, CONF_HOST: "mockhost.qweatherapi.com"},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": "qw_120.0_30.0",
                "data": {CONF_LOCATION_ID: "120.0,30.0", CONF_ENABLE_MINUTELY: False},
            }
        ],
    )
    entry.add_to_hass(hass)
    subentry = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, subentry, api, "2.0.3")
    coord._store.async_save = AsyncMock()
    coord._cache_data["minutely"] = {"code": "200", "summary": "Stale rain", "minutely": [{"fxTime": "08:00"}]}

    data = await coord._async_update_data()

    api.get_minutely.assert_not_called()
    assert not data["minutely_summary"]
    assert data["minutely_detail"] == []


async def test_enable_minutely_true_false_true_reload_lifecycle_cleans_entity_registry(hass):
    """完整 True -> False -> True 重载周期：关闭时从 Entity Registry 移除实体，重开时干净重建."""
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
                    CONF_ENABLE_MINUTELY: True,
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    sub = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    precip_uid = f"{sub.subentry_id}_precipitation_summary"
    other_sensor_uids = {
        f"{sub.subentry_id}_{key}"
        for key in (
            "aqi",
            "current_temperature",
            "current_humidity",
            "warning_info",
            "weather_summary",
        )
    }

    with (
        patch("custom_components.qweather_pro.QWeatherAPI", return_value=api),
        patch.object(QWeatherUpdateCoordinator, "async_load_cache", new=AsyncMock()),
        patch.object(QWeatherUpdateCoordinator, "async_save_cache", new=AsyncMock()),
    ):
        # 阶段 1: enable_minutely = True -> 注册全部 6 个传感器 + weather
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

        ent_reg = er.async_get(hass)
        precip_eid = ent_reg.async_get_entity_id("sensor", DOMAIN, precip_uid)
        assert precip_eid is not None
        assert hass.states.get(precip_eid) is not None
        assert hass.states.get(precip_eid).state == "No rain in 2 hours"
        assert api.get_minutely.call_count == 1
        for uid in other_sensor_uids:
            assert ent_reg.async_get_entity_id("sensor", DOMAIN, uid) is not None

        # 阶段 2: 通过子条目 reconfigure 切换为 enable_minutely = False 并触发重载
        api.get_minutely.reset_mock()
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "location"),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
        )
        assert CONF_ENABLE_MINUTELY in result["data_schema"].schema  # type: ignore[attr-defined]
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_DAILYSTEPS: "7",
                CONF_HOURLYSTEPS: "24",
                CONF_CUSTOM_UI: False,
                CONF_CUSTOM_MORE_INFO: False,
                CONF_ENABLE_MINUTELY: False,
            },
        )
        assert result["type"] == "abort"
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()

        assert sub.data[CONF_ENABLE_MINUTELY] is False
        api.get_minutely.assert_not_called()
        # precipitation_summary 必须从 Entity Registry 彻底移除，而非残留 unavailable
        assert ent_reg.async_get_entity_id("sensor", DOMAIN, precip_uid) is None
        assert hass.states.get(precip_eid) is None
        # 其余 5 个传感器与天气实体完整保留
        for uid in other_sensor_uids:
            eid = ent_reg.async_get_entity_id("sensor", DOMAIN, uid)
            assert eid is not None
            assert hass.states.get(eid) is not None
        assert ent_reg.async_get_entity_id("weather", DOMAIN, f"{sub.subentry_id}_weather") is not None

        # 阶段 3: 切回 enable_minutely = True 并触发重载 -> 干净重建实体并恢复轮询
        api.get_minutely.reset_mock()
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "location"),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": sub.subentry_id},
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_DAILYSTEPS: "7",
                CONF_HOURLYSTEPS: "24",
                CONF_CUSTOM_UI: False,
                CONF_CUSTOM_MORE_INFO: False,
                CONF_ENABLE_MINUTELY: True,
            },
        )
        assert result["type"] == "abort"
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()

        assert sub.data[CONF_ENABLE_MINUTELY] is True
        assert api.get_minutely.call_count == 1
        recreated_eid = ent_reg.async_get_entity_id("sensor", DOMAIN, precip_uid)
        assert recreated_eid is not None
        assert hass.states.get(recreated_eid) is not None
        assert hass.states.get(recreated_eid).state == "No rain in 2 hours"
