"""Slice A4 单测：预警生命周期解析、V1 字典/字符串取消码过滤与全量活跃预警暴露。"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

try:
    from custom_components.qweather_pro.coordinator import QWeatherUpdateCoordinator
    from custom_components.qweather_pro.sensor import QWeatherSensor, SENSOR_DESCRIPTIONS

    _HA_OK = True
except Exception:  # pragma: no cover - 本地缺依赖时跳过
    _HA_OK = False

pytestmark = pytest.mark.skipif(not _HA_OK, reason="requires homeassistant environment")


class _SliceA4Harness:
    """独立测试替身，避免跨切片依赖共享测试辅助函数."""

    _INACTIVE_WARNING_STATUSES = QWeatherUpdateCoordinator._INACTIVE_WARNING_STATUSES
    _CLEAR_HEADLINE_RE = QWeatherUpdateCoordinator._CLEAR_HEADLINE_RE
    _extract_alert_state_tokens = staticmethod(
        QWeatherUpdateCoordinator._extract_alert_state_tokens
    )
    _normalize_alert_status = staticmethod(
        QWeatherUpdateCoordinator._normalize_alert_status
    )
    _is_warning_expired = staticmethod(QWeatherUpdateCoordinator._is_warning_expired)
    _parse_warnings = QWeatherUpdateCoordinator._parse_warnings


def _warning_sensor():
    return next(d for d in SENSOR_DESCRIPTIONS if d.key == "warning_info")


def test_v1_dict_message_type_cancel_filtered_with_neutral_headline():
    """真实 QWeather V1 格式 messageType: {'code': 'cancel'} 在中性标题下也必须被过滤."""
    c = _SliceA4Harness()
    now_dt = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
    raw = [
        {
            "id": "w-v1-cancel-minimal",
            "messageType": {"code": "cancel"},
            "expireTime": "2026-08-16T18:00:00+00:00",
            "headline": "Wind Advisory",
            "description": "Strong gusts expected earlier.",
        },
        {
            "id": "w-v1-cancel-with-name",
            "messageType": {"code": "cancel", "name": "Cancel"},
            "status": "active",
            "expireTime": "2026-08-16T18:00:00+00:00",
            "headline": "市气象台大风蓝色预警",
        },
        {
            "id": "w-v1-issue-active",
            "messageType": {"code": "issue", "name": "Issue"},
            "status": {"code": "active", "name": "Active"},
            "effectiveTime": "2026-08-16T10:00:00+00:00",
            "expireTime": "2026-08-16T18:00:00+00:00",
            "headline": "市气象台大风黄色预警",
        },
    ]

    parsed = QWeatherUpdateCoordinator._parse_warnings(c, raw, now_dt)
    assert [w["id"] for w in parsed] == ["w-v1-issue-active"]
    assert parsed[0]["status"] == "active"
    assert parsed[0]["effective_time"] == "2026-08-16T10:00:00+00:00"
    assert parsed[0]["expire_time"] == "2026-08-16T18:00:00+00:00"


@pytest.mark.parametrize(
    "code",
    [
        "cancel",
        "cancelled",
        "canceled",
        "clear",
        "cleared",
        "expired",
        "ended",
        "resolved",
        "revoked",
        "terminated",
    ],
)
@pytest.mark.parametrize("field", ["messageType", "status", "warningStatus"])
@pytest.mark.parametrize("as_dict", [False, True])
def test_all_cancellation_codes_filtered_for_dict_and_string_forms(code, field, as_dict):
    """messageType/status/warningStatus 的字典与字符串取消码均独立于标题被拒绝."""
    c = _SliceA4Harness()
    now_dt = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
    alert = {
        "id": f"w-{field}-{code}-{as_dict}",
        field: {"code": code, "name": code.title()} if as_dict else code,
        "expireTime": "2026-08-16T18:00:00+00:00",
        "headline": "Neutral Weather Advisory",
    }

    parsed = QWeatherUpdateCoordinator._parse_warnings(c, [alert], now_dt)
    assert parsed == []


def test_parse_warnings_lifecycle_expiry_and_clear_headlines():
    """保留未过期与缺 expireTime 的活跃预警，过滤已过期与解除类标题预警."""
    c = _SliceA4Harness()
    now_dt = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
    raw = [
        {
            "id": "w-active",
            "senderName": "市气象台",
            "issuedTime": "2026-08-16T10:00:00+00:00",
            "effectiveTime": "2026-08-16T10:00:00+00:00",
            "expireTime": "2026-08-16T18:00:00+00:00",
            "status": "active",
            "eventType": {"code": "1001", "name": "大风"},
            "severity": "moderate",
            "color": {"code": "yellow"},
            "headline": "市气象台发布大风黄色预警",
            "description": "阵风 8 级",
            "instruction": "注意防风",
        },
        {
            "id": "w-no-expire",
            "senderName": "市气象台",
            "issuedTime": "2026-08-16T11:00:00+00:00",
            "eventType": {"code": "1002", "name": "雷电"},
            "severity": "minor",
            "color": {"code": "blue"},
            "headline": "雷电蓝色预警",
            "description": "局地雷电",
        },
        {
            "id": "w-expired",
            "status": "active",
            "expireTime": "2026-08-16T11:59:59+00:00",
            "headline": "暴雨黄色预警",
        },
        {
            "id": "w-cleared-headline",
            "status": "active",
            "expireTime": "2026-08-16T18:00:00+00:00",
            "headline": "市气象台解除高温橙色预警信号",
        },
        {
            "id": "w-en-cancelled-headline",
            "status": "active",
            "expireTime": "2026-08-16T18:00:00+00:00",
            "headline": "Wind Advisory Cancelled",
        },
    ]

    parsed = QWeatherUpdateCoordinator._parse_warnings(c, raw, now_dt)
    assert [w["id"] for w in parsed] == ["w-active", "w-no-expire"]
    assert parsed[0]["effective_time"] == "2026-08-16T10:00:00+00:00"
    assert parsed[0]["expire_time"] == "2026-08-16T18:00:00+00:00"
    assert parsed[0]["status"] == "active"
    assert parsed[1]["expire_time"] is None


def test_warning_sensor_exposes_all_active_warnings(mock_coordinator):
    """多条预警并存时保留首条兼容属性并暴露完整 warnings 列表与 warning_count."""
    warnings = [
        {"id": "1", "title": "大风黄色预警", "level": "moderate", "status": "active"},
        {"id": "2", "title": "雷电蓝色预警", "level": "minor", "status": "active"},
    ]
    mock_coordinator.data = {"warning": warnings}
    entity = QWeatherSensor(mock_coordinator, "test", _warning_sensor())
    assert entity.native_value == "大风黄色预警"
    attrs = entity.extra_state_attributes
    assert attrs["id"] == "1"
    assert attrs["warnings"] == warnings
    assert attrs["warning_count"] == 2

    mock_coordinator.data = {"warning": []}
    assert entity.native_value == "without_warning"
    empty_attrs = entity.extra_state_attributes
    assert empty_attrs["warnings"] == []
    assert empty_attrs["warning_count"] == 0
