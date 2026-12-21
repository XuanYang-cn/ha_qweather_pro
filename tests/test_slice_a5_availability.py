"""Slice A5 单测：静默轮询单端点失败不触发全局退避、数据域隔离与过期数据剔除。"""
from __future__ import annotations

from datetime import timedelta
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

try:
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.qweather_pro import QWeatherRuntimeData
    from custom_components.qweather_pro.const import (
        CONF_LOCATION_ID,
        CONF_USE_TOKEN,
        DOMAIN,
        SUBENTRY_TYPE_LOCATION,
    )
    from custom_components.qweather_pro.coordinator import QWeatherUpdateCoordinator
    from custom_components.qweather_pro.sensor import QWeatherSensor, SENSOR_DESCRIPTIONS
    from custom_components.qweather_pro.services import async_setup_services
    from custom_components.qweather_pro.weather import (
        HeFengWeather,
        QWEATHER_WEATHER_DESCRIPTION,
    )

    _HA_OK = True
except Exception:  # pragma: no cover - 本地缺依赖时跳过
    _HA_OK = False

pytestmark = [
    pytest.mark.skipif(not _HA_OK, reason="requires homeassistant environment"),
    pytest.mark.usefixtures("enable_custom_integrations"),
]


def _sample_now():
    return {
        "condition": {"text": "晴", "code": "100"},
        "temperature": {"value": 25},
        "feelsLike": {"value": 27},
        "humidity": 0.5,
        "wind": {
            "direction": {"degree": 180, "compass": "南风"},
            "speed": {"value": 10},
            "scale": "3",
        },
        "windGust": {"value": 20},
        "precipitation": {"amount": {"value": 0}},
        "pressure": {"value": 1013},
        "visibility": {"value": 10000},
        "dewPoint": {"value": 15},
        "cloudCover": 0.1,
        "uvIndex": 5,
    }


def _sample_day():
    return {
        "forecastStartTime": "2026-08-16T00:00:00+00:00",
        "forecastEndTime": "2026-08-17T00:00:00+00:00",
        "astro": {
            "sunrise": "2026-08-16T05:30:00+00:00",
            "sunset": "2026-08-16T18:45:00+00:00",
            "moonPhase": "WaxingGibbous",
        },
        "temperatureMax": {"value": 30},
        "temperatureMin": {"value": 22},
        "temperatureAvg": {"value": 26},
        "uvIndexMax": 8,
        "daytime": {
            "forecastStartTime": "2026-08-16T00:00:00+00:00",
            "forecastEndTime": "2026-08-16T12:00:00+00:00",
            "condition": {"text": "晴", "code": "100", "icon": "100"},
            "temperatureMax": {"value": 30},
            "temperatureMin": {"value": 22},
            "wind": {
                "direction": {"degree": 180, "compass": "南风"},
                "speed": {"value": 10},
                "scale": "3",
            },
            "windGustMax": {"value": 20},
            "precipitation": {"amount": {"value": 0}, "probability": 0.1, "type": "none"},
            "cloudCover": 0.1,
            "humidity": 0.5,
        },
        "nighttime": {
            "forecastStartTime": "2026-08-16T12:00:00+00:00",
            "forecastEndTime": "2026-08-17T00:00:00+00:00",
            "condition": {"text": "晴", "code": "150", "icon": "150"},
            "temperatureMax": {"value": 24},
            "temperatureMin": {"value": 20},
            "wind": {
                "direction": {"degree": 200, "compass": "西南风"},
                "speed": {"value": 6},
                "scale": "2",
            },
            "windGustMax": {"value": 12},
            "precipitation": {"amount": {"value": 0}, "probability": 0.05, "type": "none"},
            "cloudCover": 0.2,
            "humidity": 0.7,
        },
    }


def _sample_hour():
    return {
        "forecastTime": "2026-08-16T08:00:00+00:00",
        "condition": {"text": "晴", "code": "100"},
        "temperature": {"value": 26},
        "feelsLike": {"value": 28},
        "humidity": 0.5,
        "wind": {
            "direction": {"degree": 180, "compass": "南风"},
            "speed": {"value": 10},
            "scale": "3",
        },
        "windGust": {"value": 18},
        "precipitation": {"amount": {"value": 0}, "probability": 0.4, "type": "rain"},
        "pressure": {"value": 1013},
        "visibility": {"value": 10000},
        "dewPoint": {"value": 15},
        "cloudCover": 0.1,
        "uvIndex": 5,
    }


def _make_healthy_api():
    api = MagicMock()
    api.get_weather_now = AsyncMock(return_value={"metadata": {}, **_sample_now()})
    api.get_forecast = AsyncMock(
        return_value={"metadata": {}, "days": [_sample_day(), _sample_day()]}
    )
    api.get_hourly = AsyncMock(return_value={"metadata": {}, "hours": [_sample_hour()]})
    api.get_air_v1 = AsyncMock(
        return_value={
            "metadata": {},
            "indexes": [{"aqi": 42, "category": "Good", "level": "1"}],
        }
    )
    api.get_warning_v1 = AsyncMock(
        return_value={
            "metadata": {},
            "alerts": [
                {
                    "id": "alert-1",
                    "headline": "High Wind Advisory",
                    "severity": "moderate",
                }
            ],
        }
    )
    api.get_minutely = AsyncMock(
        return_value={
            "code": "200",
            "summary": "Light rain in 20 minutes",
            "minutely": [{"fxTime": "2026-08-16T08:05+08:00", "precip": "0.5"}],
        }
    )
    api.get_indices = AsyncMock(
        return_value={
            "code": "200",
            "daily": [
                {
                    "date": "2026-08-16",
                    "type": "1",
                    "name": "Sport",
                    "category": "Good",
                    "level": "1",
                    "text": "Good for sport",
                }
            ],
        }
    )
    return api


def _build_coordinator(hass, api_mock):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: True, "host": "mockhost.qweatherapi.com"},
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
    subentry = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, subentry, api_mock, "2.0.3")
    coord._store.async_save = AsyncMock()
    entry.runtime_data = QWeatherRuntimeData(
        api=api_mock, coordinators={subentry.subentry_id: coord}
    )
    return entry, subentry, coord


async def test_quiet_poll_single_endpoint_failure_avoids_global_backoff_via_async_refresh(hass):
    """静默轮询仅 now 到期且连续失败时，通过真实 async_refresh 不触发全局失败与 1h 退避."""
    api = _make_healthy_api()
    _, sub, coord = _build_coordinator(hass, api)

    await coord.async_refresh()
    assert coord.last_update_success is True
    assert coord.update_interval == coord._base_interval

    sensors = {
        desc.key: QWeatherSensor(coord, sub.subentry_id, desc)
        for desc in SENSOR_DESCRIPTIONS
    }
    weather = HeFengWeather(coord, sub.subentry_id, QWEATHER_WEATHER_DESCRIPTION)
    assert weather.available is True
    assert all(entity.available is True for entity in sensors.values())

    # 模拟静默轮询：除 now 外其他端点仍在 TTL 内不触发请求，仅 now 请求失败
    api.get_weather_now = AsyncMock(return_value={"code": "500", "http_status": 500})

    # 第 1 次 now 失败：仍在容忍窗口内，全局保持成功与标准间隔
    await coord.async_refresh()
    assert coord.last_update_success is True
    assert coord.update_interval == coord._base_interval
    assert coord._consecutive_failures == 0
    assert weather.available is True

    # 第 2 次 now 失败：仅 now 归属实体不可用，健康实体仍可用，且不进入 1h 退避
    await coord.async_refresh()
    assert coord.last_update_success is True
    assert coord.update_interval == coord._base_interval
    assert coord._consecutive_failures == 0

    assert weather.available is False
    assert sensors["current_temperature"].available is False
    assert sensors["current_humidity"].available is False
    assert sensors["weather_summary"].available is False

    assert sensors["aqi"].available is True
    assert sensors["warning_info"].available is True
    assert sensors["precipitation_summary"].available is True

    # now 不可用时发布快照不得回退陈旧 now 或用 daily 伪造 now
    assert coord.data["now"] == {}
    assert coord.data["update_time"] is None
    assert coord.data["weather_abstract"] == {}
    assert coord.data["aqi"]["aqi"] == 42

    # now 恢复正常：下次刷新即刻恢复
    api.get_weather_now = AsyncMock(return_value={"metadata": {}, **_sample_now()})
    await coord.async_refresh()
    assert coord.last_update_success is True
    assert weather.available is True
    assert sensors["current_temperature"].available is True
    assert coord.data["now"]["temp"] == 25.0


async def test_partial_warning_and_air_failure_isolates_and_recovers_via_async_refresh(hass):
    """warning 单次失败与 air 连续两次失败仅隔离对应实体，且恢复后立即可用."""
    api = _make_healthy_api()
    _, sub, coord = _build_coordinator(hass, api)

    await coord.async_refresh()
    assert coord.last_update_success is True

    sensors = {
        desc.key: QWeatherSensor(coord, sub.subentry_id, desc)
        for desc in SENSOR_DESCRIPTIONS
    }
    weather = HeFengWeather(coord, sub.subentry_id, QWEATHER_WEATHER_DESCRIPTION)

    now_ts = time.time()
    api.get_warning_v1 = AsyncMock(return_value={"code": "500", "http_status": 500})
    api.get_air_v1 = AsyncMock(side_effect=RuntimeError("air timeout"))
    coord._last_update_times["warning"] = now_ts - 1000
    coord._last_update_times["air"] = now_ts - 8000

    await coord.async_refresh()
    assert coord.last_update_success is True
    assert sensors["warning_info"].available is False
    assert coord.data["warning"] == []
    assert sensors["aqi"].available is True
    assert weather.available is True

    await coord.async_refresh()
    assert coord.last_update_success is True
    assert sensors["aqi"].available is False
    assert coord.data["aqi"] == {}
    assert coord.data["weather_abstract"]["aqi_level"] is None
    assert sensors["warning_info"].available is False
    assert weather.available is True

    api.get_air_v1 = AsyncMock(
        return_value={"metadata": {}, "indexes": [{"aqi": 35, "category": "Good", "level": "1"}]}
    )
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": []})
    await coord.async_refresh()
    assert sensors["aqi"].available is True
    assert sensors["warning_info"].available is True
    assert coord.data["aqi"]["aqi"] == 35


async def test_full_outage_triggers_update_failed_and_backoff_via_async_refresh(hass):
    """冷启动全失败或全部数据域失效时才触发 UpdateFailed 与全局退避."""
    api = _make_healthy_api()
    api.get_weather_now = AsyncMock(side_effect=RuntimeError("offline"))
    api.get_forecast = AsyncMock(side_effect=RuntimeError("offline"))
    api.get_hourly = AsyncMock(side_effect=RuntimeError("offline"))
    api.get_air_v1 = AsyncMock(side_effect=RuntimeError("offline"))
    api.get_warning_v1 = AsyncMock(side_effect=RuntimeError("offline"))
    api.get_minutely = AsyncMock(side_effect=RuntimeError("offline"))
    api.get_indices = AsyncMock(side_effect=RuntimeError("offline"))

    _, sub, coord = _build_coordinator(hass, api)
    await coord.async_refresh()
    assert coord.last_update_success is False
    assert coord._consecutive_failures == 1
    assert coord.update_interval == timedelta(minutes=2)

    weather = HeFengWeather(coord, sub.subentry_id, QWEATHER_WEATHER_DESCRIPTION)
    assert weather.available is False

    # 模拟此前曾有缓存但所有数据域均已过期，再次连续全失败应进入 1h 退避
    coord._cache_data["now"] = {"metadata": {}, **_sample_now()}
    await coord.async_refresh()
    assert coord.last_update_success is False
    assert coord._consecutive_failures == 2
    assert coord.update_interval == timedelta(hours=1)


async def test_unavailable_datasets_excluded_from_weather_attrs_and_get_weather_service(hass):
    """不可用数据域不得经 coordinator.data、天气属性、温度属性或 get_weather 服务泄露陈旧值."""
    api = _make_healthy_api()
    entry, sub, coord = _build_coordinator(hass, api)
    await async_setup_services(hass)

    await coord.async_refresh()
    assert coord.last_update_success is True

    ent_reg = er.async_get(hass)
    reg_entry = ent_reg.async_get_or_create(
        "weather",
        DOMAIN,
        f"{sub.subentry_id}_weather",
        config_entry=entry,
        config_subentry_id=sub.subentry_id,
    )

    weather = HeFengWeather(coord, sub.subentry_id, QWEATHER_WEATHER_DESCRIPTION)
    temp_sensor = QWeatherSensor(
        coord,
        sub.subentry_id,
        next(d for d in SENSOR_DESCRIPTIONS if d.key == "current_temperature"),
    )

    # 确认健康时这些衍生属性与服务字段都存在
    assert weather.extra_state_attributes["sunrise"]
    assert weather.extra_state_attributes["sunset"]
    assert weather.extra_state_attributes["precip_probability"] == 40
    assert weather.extra_state_attributes["minutely_summary"] == "Light rain in 20 minutes"
    assert temp_sensor.extra_state_attributes["temp_range"] == "22°C ~ 30°C"

    # 让 daily、hourly、air、warning、minutely、indices 全部超期失效，仅 now 保持有效
    expired_ts = time.time() - 100000
    for cat in ("daily", "hourly", "air", "warning", "minutely", "indices"):
        coord._last_update_times[cat] = expired_ts
    api.get_forecast = AsyncMock(return_value={"code": "500", "http_status": 500})
    api.get_hourly = AsyncMock(return_value={"code": "500", "http_status": 500})
    api.get_air_v1 = AsyncMock(return_value={"code": "500", "http_status": 500})
    api.get_warning_v1 = AsyncMock(return_value={"code": "500", "http_status": 500})
    api.get_minutely = AsyncMock(return_value={"code": "500", "http_status": 500})
    api.get_indices = AsyncMock(return_value={"code": "500", "http_status": 500})

    await coord.async_refresh()
    assert coord.last_update_success is True
    assert weather.available is True

    # 内部仍保留 _cache_data，但对外发布快照剔除所有不可用数据域
    assert coord._cache_data["daily"].get("days")
    assert coord.data["daily"] == []
    assert coord.data["hourly"] == []
    assert coord.data["aqi"] == {}
    assert coord.data["warning"] == []
    assert coord.data["indices"] == []
    assert coord.data["minutely_summary"] is None
    assert coord.data["minutely_detail"] == []
    assert await weather.async_forecast_daily() is None
    assert await weather.async_forecast_hourly() is None
    assert await weather.async_forecast_twice_daily() is None

    # HeFengWeather.extra_state_attributes 与 current_temperature 属性均无陈旧预报/降水值
    w_attrs = weather.extra_state_attributes
    assert "sunrise" not in w_attrs
    assert "sunset" not in w_attrs
    assert "wind_scale_day" not in w_attrs
    assert "precip_probability" not in w_attrs
    assert w_attrs["minutely_summary"] is None

    t_attrs = temp_sensor.extra_state_attributes
    assert t_attrs["temp_range"] is None
    assert t_attrs["max_temp"] is None
    assert t_attrs["min_temp"] is None

    # qweather_pro.get_weather 服务同样不得返回任何不可用数据域的陈旧值
    svc_resp = await hass.services.async_call(
        DOMAIN,
        "get_weather",
        {"entity_id": reg_entry.entity_id},
        blocking=True,
        return_response=True,
    )
    assert svc_resp["daily"] == []
    assert svc_resp["hourly"] == []
    assert svc_resp["aqi"] == {}
    assert svc_resp["warning"] == []
    assert svc_resp["indices"] == []
    assert svc_resp["minutely_summary"] is None
    assert svc_resp["minutely_detail"] == []
    assert svc_resp["now"]["temp"] == 25.0

    # 中途 now 也过期（尚未触发下次刷新）：get_weather 与天气属性立刻不再返回过期 now
    coord._last_update_times["now"] = expired_ts
    svc_after_now_expired = await hass.services.async_call(
        DOMAIN,
        "get_weather",
        {"entity_id": reg_entry.entity_id},
        blocking=True,
        return_response=True,
    )
    assert svc_after_now_expired["now"] == {}
    assert svc_after_now_expired["update_time"] is None
    assert svc_after_now_expired["weather_abstract"] == {}


async def test_load_cache_discards_expired_datasets(hass):
    """冷启动恢复 .storage 缓存时仅保留有效期内条目，已过期缓存不得当新数据加载."""
    api = _make_healthy_api()
    _, _, coord = _build_coordinator(hass, api)
    now_ts = time.time()

    coord._store.async_load = AsyncMock(
        return_value={
            "cache": {
                "now": {"metadata": {}, **_sample_now()},
                "daily": {"metadata": {}, "days": [_sample_day()]},
                "warning": {"metadata": {}, "alerts": [{"headline": "stale"}]},
            },
            "updated_at": {
                "now": now_ts - 10000,     # > 2h，过期应丢弃
                "daily": now_ts - 3600,    # <= 12h，有效应保留
                "warning": now_ts - 7200,  # > 1h，过期应丢弃
            },
        }
    )

    await coord.async_load_cache()

    assert coord._cache_data["now"] == {}
    assert "now" not in coord._last_update_times
    assert coord.is_dataset_available("now") is False

    assert coord._cache_data["warning"] == {}
    assert "warning" not in coord._last_update_times
    assert coord.is_dataset_available("warning") is False

    assert coord._cache_data["daily"]["days"]
    assert coord.is_dataset_available("daily") is True
    assert coord._cache_meta["daily"]["fresh"] is False
