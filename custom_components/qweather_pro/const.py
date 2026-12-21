"""QWeather (和风天气) 集成常量定义."""
from __future__ import annotations

import logging
from typing import Any, Final, Mapping
from homeassistant.const import (
    Platform,
    CONF_API_KEY,
)

# 基础信息
DOMAIN: Final = "qweather_pro"
LOGGER = logging.getLogger(__package__)
MANUFACTURER: Final = "QWeather Pro"
ATTRIBUTION: Final = "Data provided by QWeather Pro"

# 支持的平台
PLATFORMS: Final = [
    Platform.WEATHER,
    Platform.SENSOR,
]

# 配置键名 (Config & Options)
CONF_API_KEY: Final = CONF_API_KEY
CONF_LOCATION_ID: Final = "location_id"
CONF_USE_TOKEN: Final = "use_token"
CONF_PROJECT_ID: Final = "project_id"
CONF_KEY_ID: Final = "key_id"
CONF_PRIVATE_KEY: Final = "private_key"
CONF_ISS: Final = "iss"
CONF_JWT_RECONFIGURE_CHOICE: Final = "jwt_reconfigure_choice"
# 子条目类型：位置（v1.3.0 起 1 条目 = 1 账号，位置为子条目）
SUBENTRY_TYPE_LOCATION: Final = "location"

CONF_UPDATE_INTERVAL: Final = "update_interval"
CONF_HOURLYSTEPS: Final = "hourlysteps"
CONF_DAILYSTEPS: Final = "dailysteps"
CONF_CUSTOM_UI: Final = "custom_ui"
CONF_CUSTOM_MORE_INFO: Final = "custom_more_info"
CONF_ENABLE_MINUTELY: Final = "enable_minutely"
CONF_ENABLE_WEATHER_SUMMARY: Final = "enable_weather_summary"
CONF_ENABLE_CURRENT_HUMIDITY: Final = "enable_current_humidity"
CONF_ENABLE_CURRENT_TEMPERATURE: Final = "enable_current_temperature"
CONF_ENABLE_REGIONAL_WARNING: Final = "enable_regional_warning"
CONF_WARNING_JURISDICTION: Final = "warning_jurisdiction"
CONF_DAILY_POLL_INTERVAL: Final = "daily_poll_interval"
CONF_HOURLY_POLL_INTERVAL: Final = "hourly_poll_interval"
CONF_AIR_POLL_INTERVAL: Final = "air_poll_interval"
CONF_WARNING_POLL_INTERVAL: Final = "warning_poll_interval"
CONF_INDICES_POLL_INTERVAL: Final = "indices_poll_interval"
CONF_MINUTELY_POLL_INTERVAL: Final = "minutely_poll_interval"
CONF_DATASET_VALIDITY_WINDOWS: Final = "dataset_validity_windows"
CONF_NOW_VALIDITY_MINUTES: Final = "now_validity_minutes"
CONF_DAILY_VALIDITY_MINUTES: Final = "daily_validity_minutes"
CONF_HOURLY_VALIDITY_MINUTES: Final = "hourly_validity_minutes"
CONF_AIR_VALIDITY_MINUTES: Final = "air_validity_minutes"
CONF_WARNING_VALIDITY_MINUTES: Final = "warning_validity_minutes"
CONF_INDICES_VALIDITY_MINUTES: Final = "indices_validity_minutes"
CONF_MINUTELY_VALIDITY_MINUTES: Final = "minutely_validity_minutes"

# 数据集级轮询间隔配置键与默认 TTL（秒）
DATASET_POLL_INTERVAL_KEYS: Final[dict[str, tuple[str, int]]] = {
    "daily": (CONF_DAILY_POLL_INTERVAL, 7200),
    "hourly": (CONF_HOURLY_POLL_INTERVAL, 3600),
    "air": (CONF_AIR_POLL_INTERVAL, 3600),
    "warning": (CONF_WARNING_POLL_INTERVAL, 300),
    "indices": (CONF_INDICES_POLL_INTERVAL, 3600),
    "minutely": (CONF_MINUTELY_POLL_INTERVAL, 900),
}

# 数据集级业务有效期表单键（分钟）与默认有效期（秒）
DATASET_VALIDITY_WINDOW_KEYS: Final[dict[str, tuple[str, int]]] = {
    "now": (CONF_NOW_VALIDITY_MINUTES, 7200),
    "daily": (CONF_DAILY_VALIDITY_MINUTES, 43200),
    "hourly": (CONF_HOURLY_VALIDITY_MINUTES, 14400),
    "air": (CONF_AIR_VALIDITY_MINUTES, 10800),
    "warning": (CONF_WARNING_VALIDITY_MINUTES, 3600),
    "indices": (CONF_INDICES_VALIDITY_MINUTES, 21600),
    "minutely": (CONF_MINUTELY_VALIDITY_MINUTES, 3600),
}

# 位置级 options 键（v1.3.0 起下沉 location 子条目 data；父条目 options 弃用）
LOCATION_OPTION_KEYS: Final = (
    CONF_UPDATE_INTERVAL,
    CONF_DAILYSTEPS,
    CONF_HOURLYSTEPS,
    CONF_CUSTOM_UI,
    CONF_CUSTOM_MORE_INFO,
    CONF_ENABLE_MINUTELY,
    CONF_ENABLE_WEATHER_SUMMARY,
    CONF_ENABLE_CURRENT_HUMIDITY,
    CONF_ENABLE_CURRENT_TEMPERATURE,
    CONF_ENABLE_REGIONAL_WARNING,
    CONF_WARNING_JURISDICTION,
    CONF_DAILY_POLL_INTERVAL,
    CONF_HOURLY_POLL_INTERVAL,
    CONF_AIR_POLL_INTERVAL,
    CONF_WARNING_POLL_INTERVAL,
    CONF_INDICES_POLL_INTERVAL,
    CONF_MINUTELY_POLL_INTERVAL,
    CONF_DATASET_VALIDITY_WINDOWS,
)

# 账号条目 data 白名单键：迁移/合并时只保留凭据，其余（位置、legacy 死键）全部剥离
ACCOUNT_DATA_KEYS: Final = (
    "host",
    CONF_USE_TOKEN,
    CONF_API_KEY,
    CONF_PROJECT_ID,
    CONF_KEY_ID,
    CONF_PRIVATE_KEY,
    CONF_ISS,
)

def location_options_data(use_token: bool, source: Mapping[str, Any]) -> dict[str, Any]:
    """从 source 提取位置级 options 字段（API KEY 不落轮询间隔）."""
    data: dict[str, Any] = {
        CONF_DAILYSTEPS: source.get(CONF_DAILYSTEPS, "7"),
        CONF_HOURLYSTEPS: source.get(CONF_HOURLYSTEPS, "24"),
        CONF_CUSTOM_UI: bool(source.get(CONF_CUSTOM_UI, False)),
        CONF_CUSTOM_MORE_INFO: bool(source.get(CONF_CUSTOM_MORE_INFO, False)),
        CONF_ENABLE_MINUTELY: bool(source.get(CONF_ENABLE_MINUTELY, True)),
        CONF_ENABLE_WEATHER_SUMMARY: bool(source.get(CONF_ENABLE_WEATHER_SUMMARY, True)),
        CONF_ENABLE_CURRENT_HUMIDITY: bool(source.get(CONF_ENABLE_CURRENT_HUMIDITY, True)),
        CONF_ENABLE_CURRENT_TEMPERATURE: bool(
            source.get(CONF_ENABLE_CURRENT_TEMPERATURE, True)
        ),
    }
    if CONF_ENABLE_REGIONAL_WARNING in source:
        data[CONF_ENABLE_REGIONAL_WARNING] = bool(source[CONF_ENABLE_REGIONAL_WARNING])
    if use_token:
        data[CONF_UPDATE_INTERVAL] = source.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        for conf_key, _default_ttl in DATASET_POLL_INTERVAL_KEYS.values():
            if conf_key in source:
                try:
                    minutes = int(source[conf_key])
                except (TypeError, ValueError):
                    continue
                if minutes > 0:
                    data[conf_key] = minutes
    validity_windows: dict[str, int] = {}
    if isinstance(source.get(CONF_DATASET_VALIDITY_WINDOWS), Mapping):
        for cat, raw_sec in source[CONF_DATASET_VALIDITY_WINDOWS].items():
            try:
                sec = int(raw_sec)
            except (TypeError, ValueError):
                continue
            if sec > 0:
                validity_windows[str(cat)] = sec
    for cat, (form_key, _default_sec) in DATASET_VALIDITY_WINDOW_KEYS.items():
        if form_key in source and source[form_key] is not None:
            try:
                minutes = int(source[form_key])
            except (TypeError, ValueError):
                continue
            if minutes > 0:
                validity_windows[cat] = minutes * 60
    if validity_windows:
        data[CONF_DATASET_VALIDITY_WINDOWS] = validity_windows
    return data


def resolve_dataset_ttl(options: Mapping[str, Any] | None, category: str) -> int:
    """解析单个数据域的缓存 TTL（秒）；未配置或非法时回退上游默认值."""
    spec = DATASET_POLL_INTERVAL_KEYS.get(category)
    if spec is None:
        return 0
    conf_key, default_ttl = spec
    if options and conf_key in options:
        try:
            minutes = int(options[conf_key])
        except (TypeError, ValueError):
            pass
        else:
            if minutes > 0:
                return minutes * 60
    return default_ttl


def resolve_dataset_validity_window(
    options: Mapping[str, Any] | None, category: str, default_window: int | None
) -> tuple[int | None, bool]:
    """解析单个数据域的业务有效期（秒）及是否由用户显式覆盖."""
    if options and isinstance(options.get(CONF_DATASET_VALIDITY_WINDOWS), Mapping):
        raw = options[CONF_DATASET_VALIDITY_WINDOWS].get(category)
        if raw is not None:
            try:
                seconds = int(raw)
            except (TypeError, ValueError):
                pass
            else:
                if seconds > 0:
                    return seconds, True
    return default_window, False

ATTR_UPDATE_TIME: Final = "update_time"
ATTR_AQI: Final = "aqi"
ATTR_SUGGESTION: Final = "suggestion"

DEFAULT_NAME: Final = "和风天气Pro"
DEFAULT_UPDATE_INTERVAL: Final = 15
API_KEY_UPDATE_INTERVAL: Final = 100

def resolve_update_interval(
    options: "Mapping[str, Any] | None", use_token: bool
) -> int:
    """选择轮询间隔（分钟）。"""
    if not use_token:
        # API KEY：强制 100 分钟，忽略任何用户/残留配置
        return API_KEY_UPDATE_INTERVAL
    if options and CONF_UPDATE_INTERVAL in options:
        try:
            value = int(options[CONF_UPDATE_INTERVAL])  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass
        else:
            if value > 0:
                return value
    return DEFAULT_UPDATE_INTERVAL

# 生活指数类型映射 (QWeather API v7)
SUGGESTION_TYPE_MAP: Final[dict[str, str]] = {
    "1": "sport",    "2": "cw",       "3": "drsg",     "4": "fishing",
    "5": "uv",       "6": "trav",     "7": "ag",       "8": "comf",
    "9": "flu",      "10": "air",     "11": "ac",      "12": "gls",
    "13": "mu",      "14": "dc",      "15": "ptfc",    "16": "fsh",
}

# HA 语言代码 → 和风天气语言代码
LANGUAGE_MAP: Final[dict[str, str]] = {
    # 中文系列
    "zh-Hans": "zh",       # 简体中文
    "zh-Hant": "zh-hant",  # 繁体中文
    "zh-HK": "zh-hant",    # 香港繁体
    "zh-TW": "zh-hant",    # 台湾繁体

    # 英文
    "en": "en",
    "en-GB": "en",
    "en-US": "en",

    # 欧洲语系
    "de": "de",            # 德语
    "es": "es",            # 西班牙语
    "fr": "fr",            # 法语
    "it": "it",            # 意大利语
    "nl": "nl",            # 荷兰语
    "el": "el",            # 希腊语
    "sv": "sv",            # 瑞典语
    "pl": "pl",            # 波兰语
    "tr": "tr",            # 土耳其语
    "cs": "cs",            # 捷克语
    "et": "et",            # 爱沙尼亚语
    "fi": "fi",            # 芬兰语
    "is": "is",            # 冰岛语
    "nb": "nb",            # 挪威语 (Bokmål)
    "no": "nb",            # 挪威语回退

    # 亚洲语系
    "ja": "ja",            # 日语
    "ko": "ko",            # 韩语
    "ru": "ru",            # 俄语
    "hi": "hi",            # 印地语
    "th": "th",            # 泰语
    "vi": "vi",            # 越南语
    "ms": "ms",            # 马来语
    "id": "id",            # 印尼语
    "fil": "fil",          # 菲律宾语

    # 中东/其他
    "ar": "ar",            # 阿拉伯语
    "he": "he",            # 希伯来语
    "pt": "pt",            # 葡萄牙语
    "pt-BR": "pt",         # 巴西葡萄牙语
    "bn": "bn",            # 孟加拉语
    "la": "la",            # 拉丁语
}

