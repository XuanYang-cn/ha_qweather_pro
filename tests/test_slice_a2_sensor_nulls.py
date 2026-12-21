"""Slice A2 单测：AQI 与分钟降水摘要缺测返回 None，不再使用占位字符串。"""
from __future__ import annotations

import pytest

try:
    from custom_components.qweather_pro.sensor import (
        QWeatherSensor,
        SENSOR_DESCRIPTIONS,
    )

    _HA_OK = True
except Exception:  # pragma: no cover - 本地缺依赖时跳过
    _HA_OK = False

pytestmark = pytest.mark.skipif(not _HA_OK, reason="requires homeassistant environment")


def _sensor(key: str):
    return next(d for d in SENSOR_DESCRIPTIONS if d.key == key)


def test_aqi_missing_returns_none_without_placeholders(mock_coordinator):
    """AQI 缺测时 native_value 与缺失属性均为 None，不伪造 'unknown'/'stations_info'/'--'."""
    mock_coordinator.data = {"aqi": {"pm2p5": None, "pm2p5_unit": None}}
    entity = QWeatherSensor(mock_coordinator, "test", _sensor("aqi"))
    assert entity.native_value is None
    attrs = entity.extra_state_attributes
    assert attrs["stations"] is None
    assert attrs["pm2p5"] is None
    assert attrs["pm10"] is None
    assert attrs["no2"] is None
    assert attrs["so2"] is None
    assert attrs["o3"] is None
    assert attrs["co"] is None
    assert attrs["primary_pollutant"] is None
    assert attrs["health_effect"] is None
    assert attrs["health_advice"] is None


def test_aqi_stations_passthrough_when_present(mock_coordinator):
    """AQI 存在有效 stations 与污染物时正常透传与格式化."""
    mock_coordinator.data = {
        "aqi": {
            "category": "优",
            "aqi": 35,
            "pm2p5": 12,
            "pm2p5_unit": "μg/m3",
            "stations": [{"id": "s1", "name": "站点A"}],
        }
    }
    entity = QWeatherSensor(mock_coordinator, "test", _sensor("aqi"))
    assert entity.native_value == "优"
    attrs = entity.extra_state_attributes
    assert attrs["pm2p5"] == "12 μg/m3"
    assert attrs["stations"] == [{"id": "s1", "name": "站点A"}]


def test_precipitation_summary_missing_returns_none(mock_coordinator):
    """无分钟降水摘要时返回 None 而非空字符串."""
    mock_coordinator.data = {"minutely_summary": ""}
    entity = QWeatherSensor(mock_coordinator, "test", _sensor("precipitation_summary"))
    assert entity.native_value is None

    mock_coordinator.data = {"minutely_summary": None}
    assert entity.native_value is None
