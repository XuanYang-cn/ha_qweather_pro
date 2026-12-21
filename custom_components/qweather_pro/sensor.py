"""QWeather (和风天气) 传感器平台."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import QWeatherConfigEntry
from .const import ATTRIBUTION, DOMAIN, LOGGER
from .coordinator import QWeatherUpdateCoordinator

@dataclass(frozen=True, kw_only=True)
class QWeatherSensorEntityDescription(SensorEntityDescription):
    """自定义描述类，确保 key 用于唯一标识，translation_key 用于命名."""
    value_fn: Callable[[dict[str, Any]], Any]
    attr_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None


def _warning_attributes(data: dict[str, Any]) -> dict[str, Any]:
    """气象预警传感器的附加属性：兼容首条预警字段并暴露全部生效预警列表."""
    warnings = data.get("warning") or []
    attrs: dict[str, Any] = {}
    if warnings and isinstance(warnings[0], dict):
        attrs.update(warnings[0])
    attrs["warnings"] = list(warnings)
    attrs["warning_count"] = len(warnings)
    if isinstance(data.get("warning_contract"), dict):
        attrs["warning_contract"] = data["warning_contract"]
    return attrs


def _current_temp_attributes(data: dict[str, Any]) -> dict[str, Any]:
    """当前温度传感器的附加属性：今日范围 / 最高 / 最低 / 体感 / 露点."""
    now = data.get("now") or {}
    daily = data.get("daily") or []
    first = daily[0] if daily else {}
    t_min = first.get("temp_min")
    t_max = first.get("temp_max")
    temp_range = (
        f"{int(t_min)}°C ~ {int(t_max)}°C"
        if t_min is not None and t_max is not None
        else None
    )
    return {
        "temp_range": temp_range,
        "max_temp": t_max,
        "min_temp": t_min,
        "temp_avg": first.get("temp_avg"),
        "feels_like": now.get("feelsLike"),
        "dew_point": now.get("dew"),
    }


def _format_pollutant(aqi: dict[str, Any], key: str, default_unit: str) -> str | None:
    """格式化污染物浓度；缺测返回 None，避免拼出占位字符串."""
    value = aqi.get(key)
    if value is None:
        return None
    unit = aqi.get(f"{key}_unit") or default_unit
    return f"{value} {unit}"


def _aqi_attributes(data: dict[str, Any]) -> dict[str, Any]:
    """空气质量传感器的附加属性."""
    aqi = data.get("aqi") or {}
    return {
        # 基础数据
        "aqi_value": aqi.get("aqi"),
        "aqi_level": aqi.get("level"),
        "primary_pollutant": aqi.get("primary"),
        # 污染物浓度（缺测为 None，不伪造 '--' 或 'None μg/m3'）
        "pm2p5": _format_pollutant(aqi, "pm2p5", "μg/m3"),
        "pm10": _format_pollutant(aqi, "pm10", "μg/m3"),
        "no2": _format_pollutant(aqi, "no2", "ppb"),
        "so2": _format_pollutant(aqi, "so2", "ppb"),
        "o3": _format_pollutant(aqi, "o3", "ppb"),
        "co": _format_pollutant(aqi, "co", "ppm"),
        # 健康建议 (V1 接口的精华字段)
        "health_effect": aqi.get("health_effect"),
        "health_advice": aqi.get("health_advice"),
        # 监测站信息（无数据时为 None，不使用占位字符串）
        "stations": aqi.get("stations"),
    }


def _rain_guidance_attributes(data: dict[str, Any]) -> dict[str, Any]:
    """当日降雨提示传感器属性：状态与当日截止时间."""
    guidance = data.get("daily_rain_guidance")
    if isinstance(guidance, dict):
        return {
            "state": guidance.get("state") or "unconfirmed",
            "window_end": guidance.get("window_end"),
        }
    return {"state": "unconfirmed", "window_end": None}


SENSOR_DESCRIPTIONS: tuple[QWeatherSensorEntityDescription, ...] = (
    QWeatherSensorEntityDescription(
        key="aqi",
        translation_key="aqi",
        icon="mdi:air-filter",
        value_fn=lambda data: (data.get("aqi") or {}).get("category") or None,
        attr_fn=_aqi_attributes,
    ),
    QWeatherSensorEntityDescription(
        key="current_temperature",
        translation_key="current_temperature",
        icon="mdi:thermometer",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=lambda data: (data.get("now") or {}).get("temp"),
        attr_fn=_current_temp_attributes,
    ),
    QWeatherSensorEntityDescription(
        key="current_humidity",
        translation_key="current_humidity",
        icon="mdi:water-percent",
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda data: (data.get("now") or {}).get("humidity"),
    ),
    QWeatherSensorEntityDescription(
        key="warning_info",
        translation_key="warning_info",
        icon="mdi:alert-decagram",
        value_fn=lambda data: (
            data["warning"][0].get("title") or "without_warning"
            if data.get("warning")
            else "without_warning"
        ),
        attr_fn=_warning_attributes,
    ),
    QWeatherSensorEntityDescription(
        key="precipitation_summary",
        translation_key="precipitation_summary",
        icon="mdi:message-text-clock",
        value_fn=lambda data: data.get("minutely_summary") or None,
        attr_fn=lambda data: {
            # 时间属性 HH:mm → 浓度；单条脏数据跳过，不得炸掉整个属性构建
            (fx_time.split("T")[1] if "T" in fx_time else fx_time)[:5]: f"{item.get('precip')} mm"
            for item in data.get("minutely_detail", [])
            if (fx_time := item.get("fxTime"))
        } if data.get("minutely_detail") else {},
    ),
    QWeatherSensorEntityDescription(
        key="weather_summary",
        translation_key="weather_summary",
        icon="mdi:weather-partly-cloudy",
        value_fn=lambda data: data.get("weather_abstract", {}).get("tonight_text"),
        attr_fn=lambda data: data.get("weather_abstract", {}),
    ),
)

EXTRA_SENSOR_DESCRIPTIONS: tuple[QWeatherSensorEntityDescription, ...] = (
    QWeatherSensorEntityDescription(
        key="daily_rain_guidance",
        translation_key="daily_rain_guidance",
        icon="mdi:umbrella-outline",
        value_fn=lambda data: (
            (data.get("daily_rain_guidance") or {}).get("state") or "unconfirmed"
        ),
        attr_fn=_rain_guidance_attributes,
    ),
)

ALL_SENSOR_DESCRIPTIONS: tuple[QWeatherSensorEntityDescription, ...] = (
    *SENSOR_DESCRIPTIONS,
    *EXTRA_SENSOR_DESCRIPTIONS,
)

async def async_setup_entry(
    hass: HomeAssistant,
    entry: QWeatherConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """设置平台实体（每位置一组）."""
    runtime = entry.runtime_data
    ent_reg = er.async_get(hass) if hass is not None else None
    for subentry_id, coordinator in runtime.coordinators.items():
        enabled_descriptions = []
        for description in ALL_SENSOR_DESCRIPTIONS:
            if coordinator.is_sensor_enabled(description.key):
                enabled_descriptions.append(description)
            elif ent_reg is not None:
                stale_entity_id = ent_reg.async_get_entity_id(
                    "sensor", DOMAIN, f"{subentry_id}_{description.key}"
                )
                if stale_entity_id is not None:
                    ent_reg.async_remove(stale_entity_id)
        async_add_entities(
            (
                QWeatherSensor(coordinator, subentry_id, description)
                for description in enabled_descriptions
            ),
            config_subentry_id=subentry_id,
        )
class QWeatherSensor(CoordinatorEntity[QWeatherUpdateCoordinator], SensorEntity):
    """和风天气传感器."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: QWeatherUpdateCoordinator,
        subentry_id: str,
        description: QWeatherSensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)

        self.entity_description = description
        self._attr_unique_id = f"{subentry_id}_{description.key}"
        self._attr_translation_key = description.translation_key
        self._attr_device_info = coordinator.device_info

    _SENSOR_DATASETS: dict[str, tuple[str, ...]] = {
        "aqi": ("air",),
        "current_temperature": ("now",),
        "current_humidity": ("now",),
        "warning_info": ("warning",),
        "precipitation_summary": ("minutely",),
        "weather_summary": ("now", "daily"),
    }

    @property
    def available(self) -> bool:
        """按实体归属的数据域判定可用性，单端点故障仅隔离对应实体."""
        if not super().available:
            return False
        datasets = self._SENSOR_DATASETS.get(self.entity_description.key, ())
        if not datasets:
            return True
        return all(
            self.coordinator.is_dataset_available(dataset)
            for dataset in datasets
        )

    @property
    def native_value(self) -> Any:
        """从 Coordinator 获取数据."""
        if not self.coordinator.data:
            return None
        data = self.coordinator.data
        if isinstance(self.coordinator, QWeatherUpdateCoordinator) and isinstance(data, dict):
            data = self.coordinator.filter_available_data(data)
        return self.entity_description.value_fn(data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """添加额外属性."""
        attrs = {"attribution": ATTRIBUTION}
        if self.entity_description.attr_fn:
            try:
                data = self.coordinator.data
                if isinstance(self.coordinator, QWeatherUpdateCoordinator) and isinstance(data, dict):
                    data = self.coordinator.filter_available_data(data)
                attrs.update(self.entity_description.attr_fn(data))
            except Exception:  # noqa: BLE001 - 属性构建失败不影响传感器状态本身
                # 静默吞异常掩盖数据问题：至少留 debug 日志定位
                LOGGER.debug(
                    "QWeather 传感器 %s 属性构建失败", self.entity_description.key, exc_info=True
                )
        return attrs