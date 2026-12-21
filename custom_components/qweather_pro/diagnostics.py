"""QWeather (和风天气) 集成诊断支持."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from . import QWeatherRuntimeData
from .const import (
    CONF_API_KEY,
    CONF_ISS,
    CONF_KEY_ID,
    CONF_LOCATION_ID,
    CONF_PRIVATE_KEY,
    CONF_PROJECT_ID,
    CONF_WARNING_JURISDICTION,
)
from .coordinator import DATASET_VALIDITY_WINDOWS

# 敏感字段：凭据、私有 API Host、开发者 ID 与精确位置一律脱敏
TO_REDACT = {
    CONF_API_KEY,
    CONF_PRIVATE_KEY,
    CONF_PROJECT_ID,
    CONF_KEY_ID,
    CONF_ISS,
    CONF_LOCATION_ID,
    CONF_WARNING_JURISDICTION,
    "host",
    "title",
    "unique_id",
}


def _summarize_location_diagnostics(coordinator: Any) -> dict[str, Any]:
    """构建脱敏后的位置运行时摘要（白名单字段，严禁透出地名、预警文本或坐标）."""
    data = getattr(coordinator, "data", None)
    if not isinstance(data, Mapping) or not data:
        return {}

    now_raw = data.get("now")
    now_summary: dict[str, Any] = {}
    if isinstance(now_raw, Mapping):
        for key in ("condition", "temp", "humidity", "degraded"):
            if key in now_raw:
                now_summary[key] = now_raw[key]

    daily = data.get("daily")
    hourly = data.get("hourly")
    aqi = data.get("aqi")
    warnings = data.get("warning")
    contract = data.get("warning_contract")
    guidance = data.get("daily_rain_guidance")
    freshness_raw = data.get("cache_freshness")

    cache_freshness: dict[str, dict[str, Any]] = {}
    if isinstance(freshness_raw, Mapping):
        for cat, meta in freshness_raw.items():
            if isinstance(meta, Mapping):
                cache_freshness[str(cat)] = {
                    "age_seconds": meta.get("age_seconds"),
                    "fresh": bool(meta.get("fresh", False)),
                }

    dataset_availability: dict[str, bool] = {}
    is_available = getattr(coordinator, "is_dataset_available", None)
    if callable(is_available):
        for category in DATASET_VALIDITY_WINDOWS:
            dataset_availability[category] = bool(is_available(category))

    return {
        "now": now_summary,
        "daily_count": len(daily) if isinstance(daily, list) else 0,
        "hourly_count": len(hourly) if isinstance(hourly, list) else 0,
        "aqi_level": aqi.get("level") if isinstance(aqi, Mapping) else None,
        "aqi_value": aqi.get("aqi") if isinstance(aqi, Mapping) else None,
        "warning_count": len(warnings) if isinstance(warnings, list) else 0,
        "warning_contract_state": (
            contract.get("state") if isinstance(contract, Mapping) else None
        ),
        "warning_error_code": getattr(coordinator, "_last_warning_error_code", None),
        "rain_guidance_state": (
            guidance.get("state") if isinstance(guidance, Mapping) else None
        ),
        "cache_freshness": cache_freshness,
        "dataset_availability": dataset_availability,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """返回配置条目的诊断信息 (供 HA 问题上报使用)."""
    # setup 失败/重试中的 entry runtime_data 可能为 None，需判空
    runtime: QWeatherRuntimeData | None = entry.runtime_data
    payload: dict[str, Any] = {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "locations": {},
    }
    if isinstance(runtime, QWeatherRuntimeData):
        for subentry_id, coordinator in runtime.coordinators.items():
            payload["locations"][subentry_id] = _summarize_location_diagnostics(
                coordinator
            )
    return payload
