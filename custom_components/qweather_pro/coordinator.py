"""QWeather (和风天气) 数据协调器."""
from __future__ import annotations

import asyncio
import math
import re
import time
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import update_coordinator as uc
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.storage import Store
import homeassistant.util.dt as dt_util

from .api import QWeatherAPI
from .const import (
    DOMAIN, CONF_API_KEY, CONF_LOCATION_ID, CONF_USE_TOKEN,
    CONF_PROJECT_ID, CONF_KEY_ID, CONF_PRIVATE_KEY, CONF_ISS,
    SUGGESTION_TYPE_MAP, CONF_DAILYSTEPS, CONF_HOURLYSTEPS,
    CONF_ENABLE_MINUTELY, CONF_ENABLE_WEATHER_SUMMARY,
    CONF_ENABLE_CURRENT_HUMIDITY, CONF_ENABLE_CURRENT_TEMPERATURE,
    CONF_ENABLE_REGIONAL_WARNING, CONF_WARNING_JURISDICTION,
    API_KEY_UPDATE_INTERVAL, DATASET_POLL_INTERVAL_KEYS,
    resolve_dataset_ttl, resolve_dataset_validity_window,
    resolve_update_interval, LANGUAGE_MAP, LOGGER
)
from .condition import CONDITION_MAP
from .rain_guidance import daily_rain_guidance
from .warning_aggregator import (
    WarningContractError,
    WarningJurisdiction,
    build_regional_warning_contract,
    reevaluate_regional_warning_contract,
)
from .warning_timeline import (
    WARNING_TIMELINE_STORE_VERSION,
    WarningTimeline,
    warning_timeline_store_key,
)

# 各数据缓存有效期（秒）
TTL_DAILY = 7200        # 每日预报：模型更新慢，2h 足够
TTL_HOURLY = 3600       # 逐小时预报：1h 足够
TTL_AIR = 3600          # 空气质量：监测站整点发布
TTL_INDICES = 3600      # 生活指数：官方 1h 更新，对齐频率
TTL_MINUTELY = 900      # 分钟级降水：最耗额度，15min 一次
TTL_WARNING = 300        # 预警：官方 5min 更新

# 各数据域业务有效期（秒）：超过有效期未成功刷新则判定该域不可用
DATASET_VALIDITY_WINDOWS: dict[str, int] = {
    "now": 7200,        # 实况：2h
    "daily": 43200,     # 每日预报：12h
    "hourly": 14400,    # 逐小时预报：4h
    "air": 10800,       # 空气质量：3h
    "warning": 3600,    # 气象预警：1h
    "minutely": 3600,   # 分钟级降水：1h
    "indices": 21600,   # 生活指数：6h
}

# 各数据域连续失败容忍次数：warning 属于告警域，失败即降级不可用；其余允许 1 次瞬时抖动
DATASET_MAX_CONSECUTIVE_FAILURES: dict[str, int] = {
    "now": 2,
    "daily": 2,
    "hourly": 2,
    "air": 2,
    "warning": 1,
    "minutely": 2,
    "indices": 2,
}

# 持久化缓存存储版本（.storage/<DOMAIN>_cache_<subentry_id>）
CACHE_STORE_VERSION = 1
# 动态调度的安全最小唤醒间隔（秒）
MIN_UPDATE_INTERVAL_SECONDS = 60

class QWeatherUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """QWeather 数据异步调度中心（每位置一个，凭据经共享 API 客户端下发）."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        subentry: Any,
        api: QWeatherAPI,
        version: str,
    ) -> None:
        """初始化协调器（subentry 为 location 子条目）."""
        self.entry = entry
        self.subentry = subentry
        self.version = version
        self.location = subentry.data[CONF_LOCATION_ID]
        self.city_name = subentry.title
        self._consecutive_failures = 0 # 追踪连续失败次数

        update_min = resolve_update_interval(
            subentry.data, bool(entry.data.get(CONF_USE_TOKEN))
        )
        self._base_interval = timedelta(minutes=update_min)
        # 跨重启持久化缓存（纯缓存，不限制请求）；迁移后缓存文件名不变
        self._store = Store(hass, CACHE_STORE_VERSION, f"{DOMAIN}_cache_{subentry.subentry_id}")

        # 账号级 API 客户端由 setup 共享下发
        self.api = api
        self._last_warning_error_code: str | None = None

        initial_interval = self._compute_next_update_interval(
            now_ts=None, now_dt=dt_util.now()
        )
        super().__init__(
            hass, LOGGER, name=DOMAIN,
            config_entry=entry,
            update_interval=initial_interval,
        )

        # 初始化本地持久化缓存
        self._cache_data: dict[str, Any] = {
            "now": {}, "daily": {}, "hourly": {}, "air": {}, 
            "indices": {}, "warning": {}, "minutely": {}
        }
        self._last_update_times: dict[str, float] = {}
        self._dataset_failures: dict[str, int] = {}
        # 缓存新鲜度元数据: {category: {"fetched_at": 时间戳, "fresh": 本轮是否成功更新}}
        self._cache_meta: dict[str, dict] = {}
        # Layer B1: 可选的市/区双源预警聚合与 24h 时间线（未配置时回退 Layer A 单位置预警）
        self._warning_jurisdiction: WarningJurisdiction | None = (
            WarningJurisdiction.from_mapping(subentry.data.get(CONF_WARNING_JURISDICTION))
            if subentry.data.get(CONF_ENABLE_REGIONAL_WARNING) is not False
            else None
        )
        self._warning_timeline_store: Store | None = (
            Store(
                hass,
                WARNING_TIMELINE_STORE_VERSION,
                warning_timeline_store_key(subentry.subentry_id),
            )
            if self._warning_jurisdiction is not None
            else None
        )
        self._warning_timeline: WarningTimeline | None = None
        self._city_warning_coords: tuple[str, str] | None = (
            (
                self._warning_jurisdiction.city_longitude,
                self._warning_jurisdiction.city_latitude,
            )
            if self._warning_jurisdiction is not None
            and self._warning_jurisdiction.city_longitude is not None
            and self._warning_jurisdiction.city_latitude is not None
            else None
        )

    _OPTIONAL_SENSOR_FLAGS: dict[str, str] = {
        "precipitation_summary": CONF_ENABLE_MINUTELY,
        "weather_summary": CONF_ENABLE_WEATHER_SUMMARY,
        "current_humidity": CONF_ENABLE_CURRENT_HUMIDITY,
        "current_temperature": CONF_ENABLE_CURRENT_TEMPERATURE,
    }

    def is_sensor_enabled(self, sensor_key: str) -> bool:
        """判断可选传感器是否启用（默认全部 True，保持上游向后兼容）."""
        flag_key = self._OPTIONAL_SENSOR_FLAGS.get(sensor_key)
        if flag_key is None:
            return True
        return bool(self.subentry.data.get(flag_key, True))

    def _dataset_ttl(self, category: str) -> int:
        """返回指定数据域的轮询 TTL（秒），未配置时使用上游默认值；API KEY 不低于 100 分钟."""
        ttl = resolve_dataset_ttl(self.subentry.data, category)
        if not self.entry.data.get(CONF_USE_TOKEN):
            return max(ttl, API_KEY_UPDATE_INTERVAL * 60)
        return ttl

    def _active_datasets(self) -> tuple[str, ...]:
        """返回当前位置处于启用状态的数据域列表."""
        if self.minutely_enabled:
            return ("now", "daily", "hourly", "minutely", "warning", "air", "indices")
        return ("now", "daily", "hourly", "warning", "air", "indices")

    def _dataset_schedule_seconds(self, category: str, now_dt: datetime) -> int:
        """返回单个数据域在 now_dt 时刻的有效调度周期（秒）."""
        use_token = bool(self.entry.data.get(CONF_USE_TOKEN))
        base_seconds = int(self._base_interval.total_seconds())
        if category == "now":
            return base_seconds
        spec = DATASET_POLL_INTERVAL_KEYS.get(category)
        if spec is None:
            return base_seconds
        conf_key, default_ttl = spec
        if not use_token:
            raw_seconds = max(default_ttl, API_KEY_UPDATE_INTERVAL * 60)
        else:
            explicit_ttl: int | None = None
            if conf_key in self.subentry.data:
                try:
                    minutes = int(self.subentry.data[conf_key])
                except (TypeError, ValueError):
                    minutes = 0
                if minutes > 0:
                    explicit_ttl = minutes * 60
            raw_seconds = (
                explicit_ttl
                if explicit_ttl is not None
                else max(default_ttl, base_seconds)
            )
        is_night = 0 <= now_dt.hour < 5
        return raw_seconds * 2 if is_night else raw_seconds

    def _compute_next_update_interval(
        self,
        *,
        now_ts: float | None = None,
        now_dt: datetime | None = None,
        failed_categories: set[str] | None = None,
    ) -> timedelta:
        """按所有启用数据域的最早下次到期时间动态计算 coordinator 唤醒间隔."""
        ref_dt = dt_util.now() if now_dt is None else now_dt
        use_token = bool(self.entry.data.get(CONF_USE_TOKEN))
        min_floor = (
            MIN_UPDATE_INTERVAL_SECONDS
            if use_token
            else API_KEY_UPDATE_INTERVAL * 60
        )
        failed = failed_categories or set()
        deltas: list[float] = []
        for category in self._active_datasets():
            interval = self._dataset_schedule_seconds(category, ref_dt)
            if now_ts is None or category in failed:
                deltas.append(float(interval))
                continue
            last_ok = self._last_update_times.get(category)
            if last_ok is None:
                deltas.append(float(interval))
                continue
            deltas.append((last_ok + interval) - now_ts)
        earliest = min(deltas) if deltas else float(self._base_interval.total_seconds())
        clamped = max(min_floor, int(math.ceil(earliest)))
        return timedelta(seconds=clamped)

    def _dataset_validity_window(self, category: str) -> int | None:
        """返回指定数据域的有效期（秒）；未显式覆写时按轮询间隔与数据集 TTL 兜底."""
        base_window, explicit = resolve_dataset_validity_window(
            self.subentry.data, category, DATASET_VALIDITY_WINDOWS.get(category)
        )
        if base_window is None or explicit:
            return base_window
        interval_floor = (
            int(self._base_interval.total_seconds() * 2)
            if hasattr(self, "_base_interval")
            else 0
        )
        ttl_floor = self._dataset_ttl(category) * 2
        return max(base_window, interval_floor, ttl_floor)

    def is_dataset_available(self, category: str, now_ts: float | None = None) -> bool:
        """按数据域判断可用性：需存在有效期内成功记录且未达到连续失败阈值."""
        last_ok = self._last_update_times.get(category)
        if not last_ok:
            return False
        max_failures = DATASET_MAX_CONSECUTIVE_FAILURES.get(category, 2)
        if self._dataset_failures.get(category, 0) >= max_failures:
            return False
        window = self._dataset_validity_window(category)
        if window is None:
            return True
        current_ts = time.time() if now_ts is None else now_ts
        return (current_ts - last_ok) <= window

    def _has_any_valid_dataset(self, now_ts: float | None = None) -> bool:
        """判断当前是否仍有任意数据域处于有效期内且未触发失败隔离."""
        return any(
            self.is_dataset_available(category, now_ts)
            for category in DATASET_VALIDITY_WINDOWS
        )

    def _available_cache(self, now_ts: float) -> dict[str, Any]:
        """构建仅含可用数据域的只读视图，内部仍保留 _cache_data 供后续恢复参考."""
        return {
            category: (payload if self.is_dataset_available(category, now_ts) else {})
            for category, payload in self._cache_data.items()
        }

    def filter_available_data(
        self, data: dict[str, Any], now_ts: float | None = None
    ) -> dict[str, Any]:
        """返回剔除不可用数据域后的快照副本，避免服务或实体属性读取到过期缓存."""
        filtered = dict(data)
        now_ok = self.is_dataset_available("now", now_ts)
        daily_ok = self.is_dataset_available("daily", now_ts)
        if not now_ok:
            filtered["now"] = {}
            filtered["update_time"] = None
        if not daily_ok:
            filtered["daily"] = []
        if not now_ok:
            filtered["weather_abstract"] = {}
        elif not daily_ok:
            filtered["weather_abstract"] = {
                "display_state": filtered.get("now", {}).get("text_cn", "Loading"),
                "status": "loading",
            }
        if not self.is_dataset_available("hourly", now_ts):
            filtered["hourly"] = []
        if not self.is_dataset_available("air", now_ts):
            filtered["aqi"] = {}
            if (
                isinstance(filtered.get("weather_abstract"), dict)
                and "aqi_level" in filtered["weather_abstract"]
            ):
                filtered["weather_abstract"] = {
                    **filtered["weather_abstract"],
                    "aqi_level": None,
                }
        ref_dt = (
            dt_util.as_local(dt_util.utc_from_timestamp(now_ts))
            if now_ts is not None
            else dt_util.now()
        )
        if not self.is_dataset_available("warning", now_ts):
            filtered["warning"] = []
            if "warning_contract" in filtered:
                filtered["warning_contract"] = None
        elif isinstance(filtered.get("warning_contract"), dict):
            reevaluated = reevaluate_regional_warning_contract(
                filtered["warning_contract"], ref_dt
            )
            filtered["warning_contract"] = reevaluated
            filtered["warning"] = list(reevaluated.get("effective_warnings") or [])
        if not self.is_dataset_available("indices", now_ts):
            filtered["indices"] = []
        if not self.is_dataset_available("minutely", now_ts):
            filtered["minutely_summary"] = None
            filtered["minutely_detail"] = []
        if "daily_rain_guidance" in filtered:
            raw_now = (
                self._cache_data.get("now")
                if isinstance(getattr(self, "_cache_data", None), dict)
                else None
            )
            current_for_rain = (
                self._live_now_for_rain_guidance(raw_now)
                if now_ok and isinstance(raw_now, dict) and raw_now
                else (filtered.get("now") if now_ok else {})
            )
            filtered["daily_rain_guidance"] = daily_rain_guidance(
                filtered.get("hourly"),
                hourly_available=self.is_dataset_available("hourly", now_ts),
                now=ref_dt,
                local_time_zone=ref_dt.tzinfo,
                current_weather=current_for_rain,
                current_available=now_ok,
            )
        return filtered

    def _record_dataset_failure(self, category: str, res: Any) -> None:
        """记录单数据域失败次数并输出脱敏调试日志."""
        self._dataset_failures[category] = self._dataset_failures.get(category, 0) + 1
        if isinstance(res, Exception):
            LOGGER.debug("和风天气：端点 %s 刷新异常: %s", category, type(res).__name__)
        else:
            LOGGER.debug(
                "和风天气：端点 %s 返回异常响应: code=%s",
                category,
                res.get("code") if isinstance(res, dict) else type(res).__name__,
            )

    def _should_update(
        self,
        category: str,
        ttl: int | None = None,
        *,
        now_ts: float | None = None,
        now_dt: datetime | None = None,
    ) -> bool:
        """分时更新判断（含 now 门控、夜间 2× 降频与 API KEY 100m 下限）."""
        ref_ts = time.time() if now_ts is None else now_ts
        ref_dt = dt_util.now() if now_dt is None else now_dt
        last_time = self._last_update_times.get(category, 0)
        if category == "now":
            actual_ttl = int(self._base_interval.total_seconds())
            return last_time == 0 or (ref_ts - last_time) >= actual_ttl

        base_ttl = self._dataset_ttl(category) if ttl is None else ttl
        if not self.entry.data.get(CONF_USE_TOKEN):
            base_ttl = max(base_ttl, API_KEY_UPDATE_INTERVAL * 60)
        is_night = 0 <= ref_dt.hour < 5
        actual_ttl = base_ttl * 2 if is_night else base_ttl
        result = last_time == 0 or (ref_ts - last_time) >= actual_ttl

        if result and is_night:
            LOGGER.debug("QWeather 深夜降频模式生效: %s 将在 %s 秒后更新", category, actual_ttl)

        return result

    def _warning_cache_identity(self) -> tuple[str, str | None]:
        """返回当前位置预警缓存的模式与行政区标识."""
        if self._warning_jurisdiction is not None:
            return "regional", self._warning_jurisdiction.jurisdiction_key
        return "single", None

    # 持久化缓存
    async def _async_load_warning_timeline(self) -> None:
        """从 .storage 恢复最近 24 小时预警变化时间线."""
        if self._warning_jurisdiction is None or self._warning_timeline_store is None:
            return
        try:
            raw_timeline = await self._warning_timeline_store.async_load()
        except Exception as err:  # noqa: BLE001 - 时间线加载失败不应阻断启动
            LOGGER.debug("QWeather 预警时间线加载失败: %s", type(err).__name__)
            return
        self._warning_timeline = WarningTimeline.from_storage(
            raw_timeline,
            self._warning_jurisdiction.jurisdiction_key,
            dt_util.now(),
        )

    async def async_load_cache(self) -> None:
        """启动时从 .storage 恢复有效期内缓存与时间戳，丢弃已过期条目避免当新数据展示."""
        await self._async_load_warning_timeline()
        try:
            data = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - 加载失败不应阻断启动
            LOGGER.debug("QWeather 持久化缓存加载失败: %s", err)
            return
        if not isinstance(data, dict):
            return
        cache = data.get("cache")
        updated_at = data.get("updated_at")
        if not isinstance(cache, dict) or not isinstance(updated_at, dict):
            return

        expected_warning_mode, expected_warning_jkey = self._warning_cache_identity()
        warning_cache_matches = (
            data.get("warning_mode") == expected_warning_mode
            and data.get("warning_jurisdiction_key") == expected_warning_jkey
        )
        if not warning_cache_matches:
            self._cache_data["warning"] = {}
            self._last_update_times.pop("warning", None)
            self._cache_meta.pop("warning", None)

        now_ts = time.time()
        for category, payload in cache.items():
            if category not in self._cache_data or not isinstance(payload, dict) or not payload:
                continue
            if category == "warning":
                if not warning_cache_matches:
                    LOGGER.debug("QWeather 丢弃模式或行政区不匹配的持久化预警缓存")
                    continue
                if expected_warning_mode == "regional" and not isinstance(
                    payload.get("_regional_contract"), dict
                ):
                    LOGGER.debug("QWeather 丢弃缺少区域契约的持久化预警缓存")
                    continue
            raw_ts = updated_at.get(category)
            if not isinstance(raw_ts, (int, float)) or raw_ts <= 0:
                continue
            window = self._dataset_validity_window(category)
            if window is not None and (now_ts - float(raw_ts)) > window:
                LOGGER.debug("QWeather 跳过已过期持久化缓存: %s", category)
                continue
            ts = float(raw_ts)
            self._cache_data[category] = payload
            self._last_update_times[category] = ts
            self._cache_meta[category] = {"fetched_at": ts, "fresh": False}

    async def async_save_cache(self) -> None:
        """刷新成功后把缓存与时间戳落盘，供下次重启复用。"""
        warning_mode, warning_jkey = self._warning_cache_identity()
        payload = {
            "cache": dict(self._cache_data),
            "updated_at": dict(self._last_update_times),
            "warning_mode": warning_mode,
            "warning_jurisdiction_key": warning_jkey,
        }
        try:
            await self._store.async_save(payload)
        except Exception as err:  # noqa: BLE001 - 保存失败仅记日志
            LOGGER.debug("QWeather 持久化缓存保存失败: %s", err)

    @property
    def minutely_enabled(self) -> bool:
        """是否启用分钟级降水轮询（默认 True，保持与上游向后兼容）."""
        return bool(self.subentry.data.get(CONF_ENABLE_MINUTELY, True))

    def _to_f(self, val: Any, default: float | None = None) -> float | None:
        """数值安全转换工具."""
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    def _steps(self, options_val: Any, default: int, lo: int, hi: int) -> int:
        """选项步长安全解析：坏残留值回退默认，并钳制到 API 允许区间."""
        try:
            val = int(options_val)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, val))

    # V1 单位换算与本地化辅助
    def _percent(self, val: Any, default: float | None = None) -> float | None:
        """V1 比例字段 (0~1) → 百分数 (0-100). 湿度/云量/降水概率通用."""
        v = self._to_f(val, default)
        return round(v * 100) if v is not None else None

    def _speed_kmh(self, val: Any, default: float | None = None) -> float | None:
        """V1 风速 (m/s) → km/h (×3.6)，匹配 WeatherEntity 声明的 km/h 单位."""
        v = self._to_f(val, default)
        return round(v * 3.6, 1) if v is not None else None

    def _vis_km(self, val: Any, default: float | None = None) -> float | None:
        """V1 能见度 (m) → km (÷1000)，匹配 WeatherEntity 声明的 km 单位."""
        v = self._to_f(val, default)
        return round(v / 1000) if v is not None else None

    def _to_utc_iso(self, dt_str: str | None) -> str | None:
        """V1 时间字段 (UTC date-time，可能带 Z 后缀) → UTC RFC3339 ISO 字符串."""
        if not dt_str:
            return None
        try:
            parsed = dt_util.parse_datetime(dt_str.replace("Z", "+00:00"))
            if parsed is None:
                return None
            return dt_util.as_utc(parsed).isoformat()
        except (TypeError, ValueError):
            return None

    def _to_local_hm(self, dt_str: str | None) -> str | None:
        """V1 天文时间 (UTC date-time) → HA 本地时区 HH:MM 字符串 (兼容 v7 展示格式)."""
        if not dt_str:
            return None
        try:
            parsed = dt_util.parse_datetime(dt_str.replace("Z", "+00:00"))
            if parsed is None:
                return None
            return dt_util.as_local(parsed).strftime("%H:%M")
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _collect_attributions(cache: dict) -> list[str]:
        """汇总各端点 attributions (V1 规范要求随数据展示)."""
        seen: list[str] = []
        for key in ("now", "daily", "hourly", "air", "warning"):
            meta = cache.get(key, {}).get("metadata", {})
            for url in meta.get("attributions", []):
                if url and url not in seen:
                    seen.append(url)
        return seen

    def _merge_now(self, now_raw: dict, daily_first: dict | None, now_dt: datetime) -> dict:
        """合并实况：current 优先，缺失时以 daily 当前时段兜底并标记 degraded."""
        degraded = False
        now_raw = now_raw or {}
        daily_first = daily_first or {}
        if not now_raw:
            # current 请求失败/完全缺失：整段视为降级数据（即使 daily 也无值可兜）
            degraded = True

        # 时段选择：与 V1 时段定义一致 (本地 07:00-19:00 为白天)
        is_day = 7 <= now_dt.hour < 19
        seg = daily_first.get("daytime" if is_day else "nighttime", {})
        seg = seg if isinstance(seg, dict) else {}

        def pick(cur_val: Any, daily_val: Any, default: Any = None) -> Any:
            """current 优先；缺失时用 daily 兜底并标记 degraded."""
            nonlocal degraded
            if cur_val is not None:
                return cur_val
            if daily_val is not None:
                degraded = True
                return daily_val
            return default

        now_condition = now_raw.get("condition", {})
        now_wind = now_raw.get("wind", {})
        now_wind_dir = now_wind.get("direction", {})
        seg_cond = seg.get("condition", {})
        seg_wind = seg.get("wind", {})
        seg_wind_dir = seg_wind.get("direction", {})

        # 当前温度：current 优先，缺失时用 daily 日均温近似 (temperatureAvg)
        cur_temp = self._to_f(now_raw.get("temperature", {}).get("value"))
        if cur_temp is not None:
            temp = cur_temp
        elif self._to_f(daily_first.get("temperatureAvg", {}).get("value")) is not None:
            temp = self._to_f(daily_first.get("temperatureAvg", {}).get("value"))
            degraded = True
        else:
            temp = None

        # 输出字段顺序与 current API 文档保持一致 (便于对照维护)：
        merged = {
            # condition: {text, code}
            "text_cn": pick(
                now_condition.get("text"), seg_cond.get("text"), "Unknown"),
            "condition": pick(
                CONDITION_MAP.get(now_condition.get("code")),
                CONDITION_MAP.get(seg_cond.get("code")), "exceptional"),
            "icon": pick(now_condition.get("code"), seg_cond.get("code")),
            # temperature: {value, unit}
            "temp": temp,
            # feelsLike: {value, unit}
            "feelsLike": self._to_f(now_raw.get("feelsLike", {}).get("value")),
            # humidity [0,1]→百分数；未知交 None（0% 是错误数据而非无数据）
            "humidity": self._percent(pick(now_raw.get("humidity"), seg.get("humidity"))),
            # wind 同理：wind360 默认 0 是正北风、风速 0 是无风，均语义错误
            "wind360": self._to_f(pick(
                now_wind_dir.get("degree"), seg_wind_dir.get("degree"))),
            "windDir": pick(now_wind_dir.get("compass"), seg_wind_dir.get("compass")),
            "windSpeed": self._speed_kmh(pick(
                now_wind.get("speed", {}).get("value"),
                seg_wind.get("speed", {}).get("value"))),
            "windScale": pick(now_wind.get("scale"), seg_wind.get("scale")),
            # windGust: {value, unit} (m/s → km/h)
            "windGust": self._speed_kmh(now_raw.get("windGust", {}).get("value")),
            # precipitation: {amount{value,unit}, intensity{value,unit}, type}
            "precip": self._to_f(pick(
                now_raw.get("precipitation", {}).get("amount", {}).get("value"),
                seg.get("precipitation", {}).get("amount", {}).get("value")), 0.0),
            "precipIntensity": self._to_f(now_raw.get("precipitation", {}).get("intensity", {}).get("value"), 0.0),
            "precipType": now_raw.get("precipitation", {}).get("type"),
            # pressure: {value, unit}
            "pressure": self._to_f(now_raw.get("pressure", {}).get("value")),
            # visibility: {value, unit} (m → km)
            "vis": self._vis_km(now_raw.get("visibility", {}).get("value")),
            # dewPoint: {value, unit}
            "dew": self._to_f(now_raw.get("dewPoint", {}).get("value")),
            # cloudCover: [0,1] → 百分数（未知交 None，同 humidity 语义）
            "cloud": self._percent(pick(now_raw.get("cloudCover"), seg.get("cloudCover"))),
            # uvIndex: [0,15]
            "uv_index": pick(now_raw.get("uvIndex"), daily_first.get("uvIndexMax")),
            # 集成自有字段（V1 实况无 obsTime）
            "degraded": degraded,
        }
        return merged

    def _live_now_for_rain_guidance(self, now_raw: dict[str, Any]) -> dict[str, Any]:
        """提取未经 daily 回退或 0.0 默认填充的原始实况观测字段供降雨提示使用."""
        if not isinstance(now_raw, dict) or not now_raw:
            return {}
        cond = now_raw.get("condition")
        cond_code = cond.get("code") if isinstance(cond, dict) else None
        precip_obj = now_raw.get("precipitation")
        amount_obj = precip_obj.get("amount") if isinstance(precip_obj, dict) else None
        raw_precip = self._to_f(
            amount_obj.get("value") if isinstance(amount_obj, dict) else None
        )
        return {
            "precip": raw_precip,
            "icon": cond_code,
            "condition": CONDITION_MAP.get(cond_code) if cond_code is not None else None,
        }

    async def _async_update_data(self) -> dict[str, Any]:
        """主抓取任务：调用 api.py 进行多端点并发请求."""
        # 国际化语言适配
        ha_lang = self.hass.config.language # 例如 "zh-Hans" 或 "fr"
        qweather_lang = LANGUAGE_MAP.get(ha_lang, "en") # 匹配不到则默认英文        
        restricted_lang = "zh" if ha_lang.startswith("zh") else "en"
        now_ts = time.time()
        now_dt = dt_util.now()
        # 本轮刷新开始：全部缓存条目标记为"未在本轮更新"，成功写缓存时再置 True
        for meta in self._cache_meta.values():
            meta["fresh"] = False
        tasks = []
        task_map = []
        # R4：options 下沉 location 子条目（步长等位置级配置读 subentry.data）
        options = self.subentry.data
        # 预处理坐标参数 (配置存储格式: "{lon},{lat}")
        try:
            lon, lat = [c.strip() for c in self.location.split(',')]
        except Exception:
            raise UpdateFailed(f"Invalid location format: {self.location}")

        # 各端点按独立周期并发抓取；仅拉取本轮已到期的数据域
        if self._should_update("now", now_ts=now_ts, now_dt=now_dt):
            tasks.append(self.api.get_weather_now(lat, lon, qweather_lang))
            task_map.append("now")

        # 逐日预报 (带 TTL 保护；V1 仅支持 1-10 天，旧配置可能残留 15/30，需钳制)
        if self._should_update("daily", self._dataset_ttl("daily"), now_ts=now_ts, now_dt=now_dt):
            d_val = self._steps(options.get(CONF_DAILYSTEPS), 7, 1, 10)
            tasks.append(self.api.get_forecast(lat, lon, d_val, qweather_lang))
            task_map.append("daily")

        # 逐小时预报 (带 TTL 保护；V1 上限 240 小时，旧配置可能残留越界值)
        if self._should_update("hourly", self._dataset_ttl("hourly"), now_ts=now_ts, now_dt=now_dt):
            h_val = self._steps(options.get(CONF_HOURLYSTEPS), 24, 1, 240)
            tasks.append(self.api.get_hourly(lat, lon, h_val, qweather_lang))
            task_map.append("hourly")

        # 分钟降水（按位置选项开关，关闭后跳过接口请求并清理遗留缓存）
        if not self.minutely_enabled:
            self._cache_data["minutely"] = {}
            self._last_update_times.pop("minutely", None)
            self._cache_meta.pop("minutely", None)
        elif self._should_update("minutely", self._dataset_ttl("minutely"), now_ts=now_ts, now_dt=now_dt):
            tasks.append(self.api.get_minutely(lat, lon, restricted_lang))
            task_map.append("minutely")

        # 预警
        if self._should_update("warning", self._dataset_ttl("warning"), now_ts=now_ts, now_dt=now_dt):
            if self._warning_jurisdiction is not None:
                tasks.append(
                    self._async_fetch_regional_warnings(lat, lon, qweather_lang, now_dt)
                )
            else:
                tasks.append(self.api.get_warning_v1(lat, lon, qweather_lang))
            task_map.append("warning")

        # 专业空气质量
        if self._should_update("air", self._dataset_ttl("air"), now_ts=now_ts, now_dt=now_dt):
            tasks.append(self.api.get_air_v1(lat, lon, qweather_lang))
            task_map.append("air")

        # 生活指数
        if self._should_update("indices", self._dataset_ttl("indices"), now_ts=now_ts, now_dt=now_dt):
            tasks.append(self.api.get_indices(lat, lon, restricted_lang))
            task_map.append("indices")

        # 手动提前刷新且无任何数据域到期时，回退拉取核心实况端点
        if not tasks:
            tasks.append(self.api.get_weather_now(lat, lon, qweather_lang))
            task_map.append("now")

        # 并发执行与结果合并
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            success_any = False
            failed_categories: set[str] = set()

            for i, res in enumerate(results):
                category = task_map[i]
                if isinstance(res, ConfigEntryAuthFailed):
                    # api 层本地认证失败（如私钥损坏）与服务端 401/403 同样上抛触发 reauth
                    raise res
                if isinstance(res, WarningContractError):
                    self._last_warning_error_code = res.error_code
                    LOGGER.warning(
                        "QWeather regional warning contract error: error_code=%s",
                        res.error_code,
                    )
                    self._record_dataset_failure(category, res)
                    failed_categories.add(category)
                    continue
                if isinstance(res, dict) and res.get("code") in ("401", "403"):
                    # API 明确返回认证/权限错误：凭据失效，进入 reauth
                    raise ConfigEntryAuthFailed(
                        translation_domain=DOMAIN,
                        translation_key="auth_failed",
                        translation_placeholders={
                            "code": str(res.get("code")),
                            "detail": QWeatherAPI.safe_error_detail(res),
                        },
                    ) from None
                if isinstance(res, dict) and (res.get("code") == "200" or "metadata" in res):
                    if res.get("http_status"):
                        if category == "warning":
                            self._last_warning_error_code = "warning_fetch_failed"
                        self._record_dataset_failure(category, res)
                        failed_categories.add(category)
                    else:
                        self._cache_data[category] = res
                        self._last_update_times[category] = now_ts
                        self._dataset_failures[category] = 0
                        self._cache_meta[category] = {"fetched_at": now_ts, "fresh": True}
                        if category == "warning":
                            self._last_warning_error_code = None
                        success_any = True
                else:
                    if category == "warning":
                        self._last_warning_error_code = "warning_fetch_failed"
                    self._record_dataset_failure(category, res)
                    failed_categories.add(category)

            if success_any:
                if self._consecutive_failures > 0:
                    LOGGER.info("和风天气：通信已恢复正常，回归标准刷新频率")
                self._consecutive_failures = 0
                self.update_interval = self._compute_next_update_interval(
                    now_ts=now_ts, now_dt=now_dt, failed_categories=failed_categories
                )
                # 落盘缓存（含时间戳），供下次重启复用
                await self.async_save_cache()
            elif self._has_any_valid_dataset(now_ts):
                # 静默轮询下仅有单端点到期且失败，但其他数据域仍有效：保持动态调度与局部可用性隔离
                self._consecutive_failures = 0
                self.update_interval = self._compute_next_update_interval(
                    now_ts=now_ts, now_dt=now_dt, failed_categories=failed_categories
                )
                LOGGER.debug("和风天气：本轮抓取未成功，但仍有有效数据域，保持局部降级运行")
            else:
                # 2026.12+ 用 UpdateFailedUnreachable（失败日志降 info 级）；旧版回退 UpdateFailed
                unreachable = getattr(uc, "UpdateFailedUnreachable", UpdateFailed)
                raise unreachable("所有 API 抓取任务均失败")

        except ConfigEntryAuthFailed:
            # 认证失效：不进入退避逻辑，直接上抛以触发 reauth 流程
            raise
        except Exception as err:
            self._consecutive_failures += 1
            # 冷启动保护逻辑
            if self._cache_data.get("now") and self._consecutive_failures >= 2:
                self.update_interval = timedelta(hours=1)
                LOGGER.warning("和风天气：持续连接失败，进入退让模式（1小时/次）")
            else:
                self.update_interval = timedelta(minutes=2)
                LOGGER.debug("和风天气：通信失败，将在 2 分钟后重试...")
            # 上抛让 coordinator 标记失败（实体 unavailable），self.data 保留供降级
            raise

        # 数据解析 (组装返回字典)
        c = self._available_cache(now_ts)
        # 安全提取各列表（任何语言下都已定义）：daily=days，hourly=hours
        now_raw = c.get("now", {})
        daily_list = c.get("daily", {}).get("days", [])
        hourly_list = c.get("hourly", {}).get("hours", [])
        air_raw = c.get("air", {})
        warning_raw = c.get("warning", {}).get("alerts", [])
        indices_list = c.get("indices", {}).get("daily", [])
        minutely_raw = c.get("minutely", {})

        # 预警深度解析与非活跃记录过滤（双源配置启用时输出 warning_contract，并在非预警轮询中重筛已过期预警）
        warning_contract: dict[str, Any] | None = None
        if self._warning_jurisdiction is not None:
            raw_contract = c.get("warning", {}).get("_regional_contract")
            if self.is_dataset_available("warning", now_ts) and isinstance(raw_contract, dict):
                warning_contract = reevaluate_regional_warning_contract(
                    raw_contract, now_dt
                )
                if self._warning_timeline is not None:
                    self._warning_timeline.prune(now_dt)
                    warning_contract["history"] = self._warning_timeline.events
                parsed_warnings = list(warning_contract.get("effective_warnings") or [])
            else:
                parsed_warnings = []
        else:
            parsed_warnings = self._parse_warnings(warning_raw, now_dt)

        # 针对 V1 空气质量的深度解析逻辑
        parsed_air = {}
        if "indexes" in air_raw and air_raw["indexes"]:
            idx = air_raw["indexes"][0]  # 默认取首项（通常为本地标准）
            primary_info = idx.get("primaryPollutant") or {}
            health_info = idx.get("health") or {}
            advice_info = health_info.get("advice") or {}

            # 污染物：优先 indexes[0].pollutants，回退顶层 pollutants（兼容不同响应结构）
            pollutant_src = idx.get("pollutants") or air_raw.get("pollutants") or []
            parsed_air = {
                # 输出顺序对齐 air-current indexes[]
                "code": idx.get("code"),
                "name": idx.get("name"),
                "aqi": idx.get("aqi"),
                "aqi_display": idx.get("aqiDisplay"),
                "category": idx.get("category"),
                "level": idx.get("level"),
                "color": idx.get("color"),
                "primary": primary_info.get("name"),
                "primary_code": primary_info.get("code"),
                "primary_fullname": primary_info.get("fullName"),
                "health_effect": health_info.get("effect"),
                "health_advice": advice_info.get("generalPopulation") if isinstance(advice_info, dict) else None,
                "health_advice_sensitive": advice_info.get("sensitivePopulation") if isinstance(advice_info, dict) else None,
                "stations": air_raw.get("stations") or None,
            }

            # 污染物浓度 + 名称
            for p in pollutant_src:
                if not isinstance(p, dict):
                    continue
                code = (p.get("code") or "").replace(".", "p")
                if not code:
                    continue
                conc = p.get("concentration") or {}
                parsed_air[code] = conc.get("value") if isinstance(conc, dict) else None
                parsed_air[f"{code}_unit"] = conc.get("unit") if isinstance(conc, dict) else None
                parsed_air[f"{code}_name"] = p.get("name")
                parsed_air[f"{code}_fullname"] = p.get("fullName")

        merged_now = (
            self._merge_now(now_raw, daily_list[0] if daily_list else None, now_dt)
            if self.is_dataset_available("now", now_ts)
            else {}
        )

        parsed_hourly = self._parse_hourly(hourly_list)
        snapshot = {
            "now": merged_now,
            "daily": self._parse_daily(daily_list),
            "hourly": parsed_hourly,
            "aqi": parsed_air,
            "warning": parsed_warnings,
            "daily_rain_guidance": daily_rain_guidance(
                parsed_hourly,
                hourly_available=self.is_dataset_available("hourly", now_ts),
                now=now_dt,
                local_time_zone=now_dt.tzinfo,
                current_weather=self._live_now_for_rain_guidance(now_raw),
                current_available=self.is_dataset_available("now", now_ts),
            ),
            "indices": self._parse_indices(indices_list),
            "city": self.city_name,
            "minutely_summary": minutely_raw.get("summary") or None,
            "minutely_detail": minutely_raw.get("minutely", []),
            "attributions": self._collect_attributions(c),
            "weather_abstract": self._generate_smart_abstract(merged_now, daily_list, now_dt),
            # 缓存新鲜度报告：age_seconds = 距上次成功抓取的秒数；fresh = 本轮是否拿到新数据
            "cache_freshness": {
                cat: {
                    "age_seconds": int(now_ts - meta.get("fetched_at", now_ts)),
                    "fresh": meta.get("fresh", False),
                }
                for cat, meta in self._cache_meta.items()
            },
            # update_time 只随 now 成功更新，避免陈旧实况配新鲜时间戳
            "update_time": (
                dt_util.as_local(
                    dt_util.utc_from_timestamp(now_fetched_at)
                ).strftime("%Y-%m-%d %H:%M:%S")
                if self.is_dataset_available("now", now_ts)
                and (now_fetched_at := self._cache_meta.get("now", {}).get("fetched_at"))
                else None
            ),
        }
        if self._warning_jurisdiction is not None:
            snapshot["warning_contract"] = warning_contract
        if not self.is_dataset_available("minutely", now_ts):
            snapshot["minutely_summary"] = None
            snapshot["minutely_detail"] = []
        return snapshot

    async def _async_resolve_city_warning_coords(self, lang: str) -> tuple[str, str]:
        """解析并缓存上级市坐标（仅查一次，错误不记录地名或坐标）."""
        if self._city_warning_coords is not None:
            return self._city_warning_coords
        assert self._warning_jurisdiction is not None
        res = await self.api.city_lookup(self._warning_jurisdiction.city_id, lang)
        if isinstance(res, dict) and res.get("code") in ("401", "403"):
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders={
                    "code": str(res.get("code")),
                    "detail": QWeatherAPI.safe_error_detail(res),
                },
            ) from None
        locations = res.get("location") if isinstance(res, dict) and res.get("code") == "200" else None
        if not isinstance(locations, list) or not locations:
            raise WarningContractError(
                "Unable to resolve city warning coordinates",
                error_code="city_lookup_failed",
            )
        match = next(
            (
                loc
                for loc in locations
                if isinstance(loc, dict)
                and str(loc.get("id", "")).strip() == self._warning_jurisdiction.city_id
            ),
            None,
        )
        if match is None:
            raise WarningContractError(
                "Unable to resolve exact city warning coordinates",
                error_code="city_lookup_failed",
            )
        try:
            city_lon = f"{round(float(match['lon']), 2)}"
            city_lat = f"{round(float(match['lat']), 2)}"
        except (KeyError, TypeError, ValueError) as err:
            raise WarningContractError(
                "Invalid city warning coordinates",
                error_code="city_lookup_failed",
            ) from err
        self._city_warning_coords = (city_lon, city_lat)
        return self._city_warning_coords

    @staticmethod
    def _extract_regional_alerts(resp: dict[str, Any]) -> list[Any]:
        """严格校验双源预警响应的 alerts 字段；仅显式 zeroResult=True 允许缺省为空列表."""
        alerts = resp.get("alerts")
        if isinstance(alerts, list):
            return alerts
        meta = resp.get("metadata")
        if alerts is None and isinstance(meta, dict) and meta.get("zeroResult") is True:
            return []
        raise WarningContractError(
            "Regional warning response has missing or non-list alerts",
            error_code="invalid_alert_list",
        )

    async def _async_fetch_regional_warnings(
        self,
        lat: str,
        lon: str,
        lang: str,
        now_dt: datetime,
    ) -> dict[str, Any]:
        """并发拉取市/区双源预警、构建原子契约并持久化 24h 时间线."""
        assert self._warning_jurisdiction is not None
        city_lon, city_lat = await self._async_resolve_city_warning_coords(lang)
        city_res, district_res = await asyncio.gather(
            self.api.get_warning_v1(city_lat, city_lon, lang),
            self.api.get_warning_v1(lat, lon, lang),
            return_exceptions=True,
        )
        for res in (city_res, district_res):
            if isinstance(res, ConfigEntryAuthFailed):
                raise res
            if isinstance(res, dict) and res.get("code") in ("401", "403"):
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key="auth_failed",
                    translation_placeholders={
                        "code": str(res.get("code")),
                        "detail": QWeatherAPI.safe_error_detail(res),
                    },
                ) from None
            if (
                not isinstance(res, dict)
                or res.get("http_status")
                or not (res.get("code") == "200" or "metadata" in res)
            ):
                raise WarningContractError(
                    "Regional warning source fetch failed",
                    error_code="warning_fetch_failed",
                )

        city_alerts = self._extract_regional_alerts(city_res)
        district_alerts = self._extract_regional_alerts(district_res)
        contract = build_regional_warning_contract(
            self._warning_jurisdiction,
            city_alerts=city_alerts,
            district_alerts=district_alerts,
            now=now_dt,
        )
        if self._warning_timeline is None:
            self._warning_timeline = WarningTimeline(
                self._warning_jurisdiction.jurisdiction_key
            )
        timeline_changed = self._warning_timeline.observe(contract, now_dt)
        contract["history"] = self._warning_timeline.events
        if timeline_changed and self._warning_timeline_store is not None:
            try:
                await self._warning_timeline_store.async_save(
                    self._warning_timeline.as_storage()
                )
            except Exception as err:  # noqa: BLE001 - 落盘失败仅记脱敏调试日志
                LOGGER.debug("QWeather 预警时间线保存失败: %s", type(err).__name__)

        attributions: list[str] = []
        for res in (city_res, district_res):
            meta = res.get("metadata")
            if isinstance(meta, dict):
                for url in meta.get("attributions", []):
                    if url and url not in attributions:
                        attributions.append(url)

        return {
            "metadata": {"attributions": attributions},
            "alerts": contract["effective_warnings"],
            "_regional_contract": contract,
        }

    def _generate_smart_abstract(self, now_merged: dict, daily: list, now_dt: datetime) -> dict[str, Any]:
        """生成智能天气摘要 (显示状态/温差/风力/AQI 等级)."""
        if not now_merged:
            return {}
        air_raw = (
            self._cache_data.get("air", {})
            if not hasattr(self, "is_dataset_available") or self.is_dataset_available("air")
            else {}
        )
        # 防御：indexes 可能为缺失或空数组 (V1 air 接口无监测站数据时返回 [])
        idx = (air_raw.get("indexes") or [{}])[0]
        
        if not daily or len(daily) < 2:
            return {"display_state": now_merged.get("text_cn", "Loading"), "status": "loading"}

        today = daily[0]
        tomorrow = daily[1]
        hour = now_dt.hour
        
        # 时段感知 (Time Period)
        if 5 <= hour < 11:
            period = "morning"
        elif 11 <= hour < 17:
            period = "afternoon"
        elif 17 <= hour < 23:
            period = "evening"
        else:
            period = "night"

        # 显示状态：5:00–17:00 今日实况，17:00–5:00 明日白天预报
        if 5 <= hour < 17:
            display_state = now_merged.get("text_cn", "Unknown")
        else:
            display_state = tomorrow.get("daytime", {}).get("condition", {}).get("text", "Unknown")

        # 气温趋势监控 (基于今日与明日最高温对比)
        t_max_today = self._to_f((today.get("temperatureMax") or {}).get("value"))
        t_max_tomorrow = self._to_f((tomorrow.get("temperatureMax") or {}).get("value"))
        if t_max_today is None or t_max_tomorrow is None:
            temp_type = "steady"        # 缺测时安全回退为平稳
        else:
            diff = t_max_tomorrow - t_max_today
            if diff >= 5:
                temp_type = "heat_surge"    # 气温剧升
            elif diff >= 2:
                temp_type = "warmer"        # 明显升温
            elif diff <= -5:
                temp_type = "cold_snap"     # 断崖式降温
            elif diff <= -2:
                temp_type = "colder"        # 明显降温
            else:
                temp_type = "steady"        # 气温平稳

        # 风力≥3 级视为有风（V1 scale 已是 number，缺测返回 None）
        wind_scale_val = self._to_f(now_merged.get("windScale"))
        if wind_scale_val is None:
            wind_status = None
        else:
            wind_scale = int(wind_scale_val)
            if wind_scale == 0:
                wind_status = "no_wind"
            elif wind_scale < 3:
                wind_status = "calm"
            else:
                wind_status = "windy"

        # 空气质量等级 (AQI Level)
        aqi_val = self._to_f(idx.get("aqi"))

        if aqi_val is None:
            aqi_level = None
        elif aqi_val <= 50:
            aqi_level = "good"
        elif aqi_val <= 100:
            aqi_level = "moderate"
        elif aqi_val <= 150:
            aqi_level = "unhealthy"
        elif aqi_val <= 200:
            aqi_level = "very_unhealthy"
        else:
            aqi_level = "hazardous"

        current_temp_val = self._to_f(now_merged.get("temp"))

        # 组装逻辑包 (全部使用英文 Key)
        return {
            "period": period, 
            "tonight_text": display_state,
            "temp_change_type": temp_type,
            "current_temp": int(current_temp_val) if current_temp_val is not None else None,
            "wind_status": wind_status, 
            "aqi_level": aqi_level, 
        }

    # 解析辅助方法 (逻辑下沉)
    def _parse_daily(self, data: list) -> list:
        """V1 每日预报解析 (days[] → 嵌套结构)."""
        result: list[dict] = []
        for d in data:
            astro = d.get("astro") or {}
            result.append({
                # forecastStartTime：查询地点本地当天 00:00 的 UTC 时刻（跨时区更准）
                "datetime": self._to_utc_iso(d.get("forecastStartTime")),
                # forecastEndTime
                "forecast_end": self._to_utc_iso(d.get("forecastEndTime")),
                # astro (时间统一转本地 HH:MM；顺序与文档 astro 对象一致)
                "astro": {
                    "sunrise": self._to_local_hm(astro.get("sunrise")),
                    "sunset": self._to_local_hm(astro.get("sunset")),
                    "astronomical_dawn": self._to_local_hm(astro.get("astronomicalDawn")),
                    "nautical_dawn": self._to_local_hm(astro.get("nauticalDawn")),
                    "civil_dawn": self._to_local_hm(astro.get("civilDawn")),
                    "astronomical_dusk": self._to_local_hm(astro.get("astronomicalDusk")),
                    "nautical_dusk": self._to_local_hm(astro.get("nauticalDusk")),
                    "civil_dusk": self._to_local_hm(astro.get("civilDusk")),
                    "solar_noon": self._to_local_hm(astro.get("solarNoon")),
                    "solar_midnight": self._to_local_hm(astro.get("solarMidnight")),
                    "moonrise": self._to_local_hm(astro.get("moonrise")),
                    "moonset": self._to_local_hm(astro.get("moonset")),
                    "moon_transit": self._to_local_hm(astro.get("moonTransit")),
                    "moon_underfoot": self._to_local_hm(astro.get("moonUnderfoot")),
                    # moonPhase (V1 英文枚举，前端经 i18n mp.* 翻译)
                    "moon_phase": astro.get("moonPhase"),
                    # (V1 无 moonPhaseIcon 字段，图标由前端按 moon_phase 推导)
                },
                # temperatureMax / temperatureMin / temperatureAvg（缺测保持 None，不以 0.0 填充）
                "temp_max": self._to_f((d.get("temperatureMax") or {}).get("value")),
                "temp_min": self._to_f((d.get("temperatureMin") or {}).get("value")),
                "temp_avg": self._to_f((d.get("temperatureAvg") or {}).get("value")),
                # uvIndexMax
                "uv_index_max": d.get("uvIndexMax"),
                # daytime / nighttime (时段结构同构)
                "daytime": self._parse_daily_period(d.get("daytime") or {}),
                "nighttime": self._parse_daily_period(d.get("nighttime") or {}),
            })
        return result

    def _parse_daily_period(self, seg: dict) -> dict:
        """V1 每日预报 daytime/nighttime 时段解析."""
        cond = seg.get("condition") or {}
        wind = seg.get("wind") or {}
        wdir = wind.get("direction") or {}
        wspeed = wind.get("speed") or {}
        precip = seg.get("precipitation") or {}
        return {
            # forecastStartTime / forecastEndTime (时段真实边界，UTC ISO)
            "start": self._to_utc_iso(seg.get("forecastStartTime")),
            "end": self._to_utc_iso(seg.get("forecastEndTime")),
            # condition: {text, code, icon} (icon 为独立字段，夜间与 code 不同，如 102/152)
            "text": cond.get("text", "Unknown"),
            "condition": CONDITION_MAP.get(cond.get("code"), "exceptional"),
            "icon": cond.get("icon") or cond.get("code"),
            # temperatureMax / temperatureMin (时段级温度区间)
            "temp_max": self._to_f((seg.get("temperatureMax") or {}).get("value")),
            "temp_min": self._to_f((seg.get("temperatureMin") or {}).get("value")),
            # wind: direction{degree, compass} / speed{value, unit} / scale
            "wind_degree": self._to_f(wdir.get("degree")),
            "wind_compass": wdir.get("compass"),
            "wind_speed": self._speed_kmh(wspeed.get("value")),
            "wind_scale": wind.get("scale"),
            # windGustMax (m/s → km/h)
            "wind_gust_max": self._speed_kmh((seg.get("windGustMax") or {}).get("value")),
            # precipitation: amount / probability (0~1 → %) / type (rain/snow/none)
            "precip_amount": self._to_f((precip.get("amount") or {}).get("value")),
            "precip_probability": self._percent(precip.get("probability")),
            "precip_type": precip.get("type"),
            # cloudCover / humidity (0~1 → %)
            "cloud": self._percent(seg.get("cloudCover")),
            "humidity": self._percent(seg.get("humidity")),
        }

    def _parse_hourly(self, data: list) -> list:
        """V1 逐小时预报解析 (hours[] → 完整字段，键名与 daily_period 约定一致)."""
        out = []
        for d in data:
            cond = d.get("condition") or {}
            temp = d.get("temperature") or {}
            feels = d.get("feelsLike") or {}
            wind = d.get("wind") or {}
            wdir = wind.get("direction") or {}
            wspeed = wind.get("speed") or {}
            wgust = wind.get("windGust") or {}
            precip = d.get("precipitation") or {}
            amount = precip.get("amount") or {}
            intensity = precip.get("intensity") or {}
            pressure = d.get("pressure") or {}
            vis = d.get("visibility") or {}
            dew = d.get("dewPoint") or {}
            out.append({
                # forecastTime
                "datetime": self._to_utc_iso(d.get("forecastTime")),
                # condition: {text, code}
                "text": cond.get("text", "Unknown"),
                "condition": CONDITION_MAP.get(cond.get("code"), "exceptional"),
                "icon": cond.get("code"),
                # temperature: {value, unit}
                "native_temperature": self._to_f(temp.get("value")),
                # feelsLike: {value, unit}
                "native_apparent_temperature": self._to_f(feels.get("value")),
                # humidity (0~1 → %)
                "native_humidity": self._percent(d.get("humidity")),
                # wind: direction{degree, compass} / speed{value, unit, scale} / windGust{value, unit}
                "native_wind_bearing": self._to_f(wdir.get("degree")),
                "wind_compass": wdir.get("compass"),
                "native_wind_speed": self._speed_kmh(wspeed.get("value")),
                "wind_scale": wspeed.get("scale"),
                "native_wind_gust_speed": self._speed_kmh(wgust.get("value")),
                # precipitation: amount{value,unit} / intensity{value,unit} / type / probability(0~1→%)
                "native_precipitation": self._to_f(amount.get("value")),
                "precipitation_intensity": self._to_f(intensity.get("value")),
                "precipitation_type": precip.get("type"),
                "precipitation_probability": self._percent(precip.get("probability")),
                # pressure: {value, unit}
                "native_pressure": self._to_f(pressure.get("value")),
                # visibility: {value, unit} (m → km)
                "native_visibility": self._vis_km(vis.get("value")),
                # dewPoint: {value, unit}
                "native_dew_point": self._to_f(dew.get("value")),
                # cloudCover (0~1 → %) / uvIndex
                "native_cloud_coverage": self._percent(d.get("cloudCover")),
                "uv_index": d.get("uvIndex"),
            })
        return out

    def _parse_indices(self, data: list) -> list:
        """生活指数解析 (v7 indices: date / type / name / level / category / text)."""
        return [{
            "date": d.get("date"),
            "type": SUGGESTION_TYPE_MAP.get(d.get("type"), "unknown"),
            "title": d.get("name"),
            "title_cn": d.get("name"),
            "brf": d.get("category"),
            "level": d.get("level"),
            "txt": d.get("text"),
        } for d in data]
    
    @property
    def device_info(self) -> DeviceInfo:
        """设备信息（挂在 location 子条目下，标识用 subentry_id）."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.subentry.subentry_id)},
            name=f"QWeather Pro {self.subentry.title}",
            manufacturer="QWeather Pro",
            model="Advanced Weather Engine",
            sw_version=str(self.version),
            configuration_url="https://console.qweather.com",
            entry_type=DeviceEntryType.SERVICE,
        )

    # 非活跃预警状态集合与保守解除标题特征
    _INACTIVE_WARNING_STATUSES: frozenset[str] = frozenset({
        "cancel",
        "canceled",
        "cancelled",
        "clear",
        "cleared",
        "revoke",
        "revoked",
        "terminate",
        "terminated",
        "expire",
        "expired",
        "ended",
        "resolved",
        "inactive",
    })
    _CLEAR_HEADLINE_RE = re.compile(
        r"(?:解除|撤销|\b(?:cancel(?:led|ed)?|revoked|terminated|all[- ]clear)\b)",
        re.IGNORECASE,
    )

    @staticmethod
    def _extract_alert_state_tokens(value: Any) -> set[str]:
        """提取预警 status/warningStatus/messageType 的归一化状态码（兼容字符串与 V1 字典）."""
        tokens: set[str] = set()
        if isinstance(value, str):
            stripped = value.strip().lower()
            if stripped:
                tokens.add(stripped)
        elif isinstance(value, dict):
            for key in ("code", "name", "type", "status"):
                sub = value.get(key)
                if isinstance(sub, str) and sub.strip():
                    tokens.add(sub.strip().lower())
        return tokens

    @staticmethod
    def _normalize_alert_status(status_raw: Any, warning_status_raw: Any) -> str | None:
        """提取对外展示的预警状态字符串（兼容字符串或 V1 {code, name} 字典）."""
        for candidate in (status_raw, warning_status_raw):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
            if isinstance(candidate, dict):
                val = candidate.get("code") or candidate.get("name")
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return None

    @staticmethod
    def _is_warning_expired(expire_raw: Any, now_dt: datetime) -> bool:
        """判断预警 expireTime 是否早于或等于当前时刻；缺失或无法解析时保守视为未过期."""
        if not isinstance(expire_raw, str) or not expire_raw.strip():
            return False
        try:
            parsed = dt_util.parse_datetime(expire_raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return False
        if parsed is None:
            return False
        if parsed.tzinfo is None:
            if now_dt.tzinfo is not None:
                parsed = parsed.replace(tzinfo=now_dt.tzinfo)
            return parsed <= now_dt
        ref_dt = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=dt_util.UTC)
        return dt_util.as_utc(parsed) <= dt_util.as_utc(ref_dt)

    def _parse_warnings(self, warning_raw: list[Any], now_dt: datetime) -> list[dict[str, Any]]:
        """解析 V1 气象预警并过滤已取消、已解除或已过期的非活跃记录."""
        parsed_warnings: list[dict[str, Any]] = []
        for a in warning_raw:
            if not isinstance(a, dict):
                continue
            status_raw = a.get("status")
            warning_status_raw = a.get("warningStatus")
            msg_type_raw = a.get("messageType")
            lifecycle_tokens = (
                self._extract_alert_state_tokens(status_raw)
                | self._extract_alert_state_tokens(warning_status_raw)
                | self._extract_alert_state_tokens(msg_type_raw)
            )
            if lifecycle_tokens & self._INACTIVE_WARNING_STATUSES:
                continue
            if self._is_warning_expired(a.get("expireTime"), now_dt):
                continue
            headline = a.get("headline")
            if isinstance(headline, str) and self._CLEAR_HEADLINE_RE.search(headline):
                continue

            event_type = a.get("eventType") or {}
            color = a.get("color") or {}
            parsed_warnings.append({
                "id": a.get("id"),
                "sender": a.get("senderName"),
                "issued": a.get("issuedTime"),
                "effective_time": a.get("effectiveTime"),
                "expire_time": a.get("expireTime"),
                "status": self._normalize_alert_status(status_raw, warning_status_raw),
                "type_code": event_type.get("code") if isinstance(event_type, dict) else None,
                "type_name": event_type.get("name") if isinstance(event_type, dict) else None,
                "level": a.get("severity"),
                "color": color.get("code") if isinstance(color, dict) else None,
                "title": headline,
                "text": a.get("description"),
                "instruction": a.get("instruction"),
            })
        return parsed_warnings
