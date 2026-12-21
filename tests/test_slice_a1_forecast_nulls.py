"""Slice A1 单测：缺测每日/逐小时预报与智能摘要数值保持 None，不以 0.0 误填。"""
from __future__ import annotations

from datetime import datetime

import pytest

try:
    from custom_components.qweather_pro.coordinator import QWeatherUpdateCoordinator

    _HA_OK = True
except Exception:  # pragma: no cover - 本地缺依赖时跳过
    _HA_OK = False

pytestmark = pytest.mark.skipif(not _HA_OK, reason="requires homeassistant environment")


class _SliceA1Harness:
    """独立测试替身，避免跨切片依赖共享测试辅助函数."""

    _to_f = QWeatherUpdateCoordinator._to_f
    _percent = QWeatherUpdateCoordinator._percent
    _speed_kmh = QWeatherUpdateCoordinator._speed_kmh
    _vis_km = QWeatherUpdateCoordinator._vis_km
    _to_utc_iso = QWeatherUpdateCoordinator._to_utc_iso
    _to_local_hm = QWeatherUpdateCoordinator._to_local_hm
    _parse_daily_period = QWeatherUpdateCoordinator._parse_daily_period
    _cache_data: dict = {}


def test_parse_daily_missing_numerics_stay_none():
    """缺测每日预报数值字段保持 None，不以 0.0 误填."""
    c = _SliceA1Harness()
    raw = [{"forecastStartTime": "2026-08-16T00:00:00+00:00", "daytime": {}, "nighttime": {}}]
    day = QWeatherUpdateCoordinator._parse_daily(c, raw)[0]
    assert day["temp_max"] is None
    assert day["temp_min"] is None
    assert day["temp_avg"] is None
    for period_key in ("daytime", "nighttime"):
        seg = day[period_key]
        for field in (
            "temp_max",
            "temp_min",
            "wind_degree",
            "wind_speed",
            "wind_gust_max",
            "precip_amount",
            "precip_probability",
            "cloud",
            "humidity",
        ):
            assert seg[field] is None, f"{period_key}.{field} should be None"


def test_parse_hourly_missing_numerics_stay_none():
    """缺测逐小时预报数值字段保持 None，不以 0.0 误填."""
    c = _SliceA1Harness()
    raw = [{"forecastTime": "2026-08-16T08:00:00+00:00", "condition": {"text": "晴", "code": "100"}}]
    hour = QWeatherUpdateCoordinator._parse_hourly(c, raw)[0]
    for field in (
        "native_temperature",
        "native_apparent_temperature",
        "native_humidity",
        "native_wind_bearing",
        "native_wind_speed",
        "native_wind_gust_speed",
        "native_precipitation",
        "precipitation_intensity",
        "precipitation_probability",
        "native_pressure",
        "native_visibility",
        "native_dew_point",
        "native_cloud_coverage",
    ):
        assert hour[field] is None, f"{field} should be None"


def test_generate_smart_abstract_handles_missing_numerics():
    """实况与预报数值缺测时智能摘要不崩溃且保持 None/steady 安全回退."""
    c = _SliceA1Harness()
    now = {"text_cn": "晴", "windScale": None, "temp": None}
    daily = [
        {"daytime": {"condition": {"text": "晴"}}},
        {"daytime": {"condition": {"text": "多云"}}},
    ]
    abstract = QWeatherUpdateCoordinator._generate_smart_abstract(
        c, now, daily, datetime(2026, 8, 16, 10)
    )
    assert abstract["temp_change_type"] == "steady"
    assert abstract["current_temp"] is None
    assert abstract["wind_status"] is None
