"""Slice A3 单测：错误日志/异常脱敏、安全错误分类、默认账号标题与迁移、诊断脱敏。"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    from homeassistant.config_entries import SOURCE_USER
    from homeassistant.const import CONF_HOST
    from homeassistant.exceptions import ConfigEntryAuthFailed
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.qweather_pro import async_setup_entry
    from custom_components.qweather_pro.api import QWeatherAPI
    from custom_components.qweather_pro.config_flow import _async_search_city
    from custom_components.qweather_pro.const import (
        CONF_API_KEY,
        CONF_ISS,
        CONF_KEY_ID,
        CONF_LOCATION_ID,
        CONF_PRIVATE_KEY,
        CONF_PROJECT_ID,
        CONF_USE_TOKEN,
        DEFAULT_NAME,
        DOMAIN,
        SUBENTRY_TYPE_LOCATION,
    )
    from custom_components.qweather_pro.coordinator import QWeatherUpdateCoordinator
    from custom_components.qweather_pro.diagnostics import (
        TO_REDACT,
        async_get_config_entry_diagnostics,
    )

    _HA_OK = True
except Exception:  # pragma: no cover - 本地缺依赖时跳过
    _HA_OK = False

pytestmark = [
    pytest.mark.skipif(not _HA_OK, reason="requires homeassistant environment"),
    pytest.mark.usefixtures("enable_custom_integrations"),
]

PRIVATE_HOST = "private-abc123.example.qweatherapi.com"
SECRET_API_KEY = "sk-very-secret-key-9988"
SECRET_KEY_ID = "KID-SECRET-7766"
SECRET_PROJECT_ID = "PROJ-SECRET-5544"
SECRET_ISS = "ISS-DEV-3322"
LAT = "31.23"
LON = "121.47"


def _all_secrets() -> tuple[str, ...]:
    return (
        PRIVATE_HOST,
        SECRET_API_KEY,
        SECRET_KEY_ID,
        SECRET_PROJECT_ID,
        SECRET_ISS,
        LAT,
        LON,
    )


def test_redact_sensitive_scrubs_host_coords_and_credentials():
    """_redact_sensitive 必须清理 Host、坐标、iss、api_key、key_id 与 project_id."""
    api = QWeatherAPI(
        session=MagicMock(),
        api_key=SECRET_API_KEY,
        use_token=True,
        project_id=SECRET_PROJECT_ID,
        key_id=SECRET_KEY_ID,
        iss=SECRET_ISS,
        host=f"https://{PRIVATE_HOST}/",
    )
    raw = (
        f"Host {PRIVATE_HOST} rejected key={SECRET_API_KEY} kid={SECRET_KEY_ID} "
        f"sub={SECRET_PROJECT_ID} iss={SECRET_ISS} at {LON},{LAT} "
        f"url=/weather/v1/current/{LAT}/{LON} lat={LAT} lon={LON}"
    )
    redacted = api._redact_sensitive(raw, extra_values=(LAT, LON))
    for secret in _all_secrets():
        assert secret not in redacted


@pytest.mark.parametrize(
    ("status", "title", "expected_detail", "expected_flow_err"),
    [
        (403, "Invalid Host", "Invalid Host", "invalid_host"),
        (401, "Invalid Token", "Unauthorized", "invalid_auth"),
    ],
)
async def test_api_and_config_flow_http_errors_never_leak_secrets(
    hass, caplog, status, title, expected_detail, expected_flow_err
):
    """403/401 错误经 api.py 与 config_flow.py 均不泄露 Host、坐标、iss 或凭据."""
    leaky_detail = (
        f"Rejected host={PRIVATE_HOST} coords={LON},{LAT} "
        f"iss={SECRET_ISS} key={SECRET_API_KEY} kid={SECRET_KEY_ID} sub={SECRET_PROJECT_ID}"
    )
    resp = MagicMock()
    resp.status = status
    resp.json = AsyncMock(
        return_value={
            "code": str(status),
            "error": {"title": title, "detail": leaky_detail},
        }
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=resp)

    api = QWeatherAPI(
        session=session,
        api_key=SECRET_API_KEY,
        use_token=False,
        project_id=SECRET_PROJECT_ID,
        key_id=SECRET_KEY_ID,
        iss=SECRET_ISS,
        host=f"https://{PRIVATE_HOST}/",
    )

    with caplog.at_level(logging.ERROR, logger="custom_components.qweather_pro"):
        locations, errors = await _async_search_city(hass, api, f"{LON},{LAT}")

    assert locations == []
    assert errors == {"base": expected_flow_err}

    # 直接调用 api.py 返回的 error_detail 也必须是安全分类标签而非原始 detail
    direct_res = await api.get_weather_now(LAT, LON, "en")
    assert direct_res["code"] == str(status)
    assert direct_res["http_status"] == status
    assert direct_res["error_detail"] == expected_detail

    for secret in _all_secrets():
        assert secret not in caplog.text
        assert secret not in direct_res["error_detail"]


async def test_api_and_config_flow_connection_errors_never_leak_secrets(hass, caplog):
    """连接异常经 api.py 与 config_flow.py 仅记录异常类型，不泄露 Host、坐标或凭据."""
    session = MagicMock()
    session.get = AsyncMock(
        side_effect=RuntimeError(
            f"Cannot connect to https://{PRIVATE_HOST}/geo/v2/city/lookup?"
            f"location={LON},{LAT}&key={SECRET_API_KEY}&iss={SECRET_ISS}"
        )
    )
    api = QWeatherAPI(
        session=session,
        api_key=SECRET_API_KEY,
        project_id=SECRET_PROJECT_ID,
        key_id=SECRET_KEY_ID,
        iss=SECRET_ISS,
        host=PRIVATE_HOST,
    )

    with (
        caplog.at_level(logging.ERROR, logger="custom_components.qweather_pro"),
        patch.object(QWeatherAPI, "request", QWeatherAPI.request.__wrapped__),
    ):
        locations, errors = await _async_search_city(hass, api, f"{LON},{LAT}")

    assert locations == []
    assert errors == {"base": "cannot_connect"}
    assert "RuntimeError" in caplog.text
    for secret in _all_secrets():
        assert secret not in caplog.text


async def test_coordinator_auth_failed_placeholders_never_leak_raw_detail(hass):
    """即使上游响应字典含原始敏感 error_detail，ConfigEntryAuthFailed 占位符仍只保留安全标签."""
    leaky_detail = (
        f"Host {PRIVATE_HOST} forbidden for iss={SECRET_ISS} "
        f"coords={LON},{LAT} key={SECRET_API_KEY} kid={SECRET_KEY_ID} sub={SECRET_PROJECT_ID}"
    )
    api = MagicMock()
    api.get_weather_now = AsyncMock(
        return_value={"code": "403", "http_status": 403, "error_detail": leaky_detail}
    )
    api.get_forecast = AsyncMock(return_value={"metadata": {}, "days": []})
    api.get_hourly = AsyncMock(return_value={"metadata": {}, "hours": []})
    api.get_air_v1 = AsyncMock(return_value={"metadata": {}, "indexes": []})
    api.get_warning_v1 = AsyncMock(return_value={"metadata": {}, "alerts": []})
    api.get_minutely = AsyncMock(return_value={"code": "200", "summary": "", "minutely": []})
    api.get_indices = AsyncMock(return_value={"code": "200", "daily": []})

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USE_TOKEN: False, CONF_HOST: PRIVATE_HOST, CONF_API_KEY: SECRET_API_KEY},
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": "qw_121.47_31.23",
                "data": {CONF_LOCATION_ID: f"{LON},{LAT}"},
            }
        ],
    )
    entry.add_to_hass(hass)
    subentry = entry.get_subentries_of_type(SUBENTRY_TYPE_LOCATION)[0]
    coord = QWeatherUpdateCoordinator(hass, entry, subentry, api, "2.0.3")

    with pytest.raises(ConfigEntryAuthFailed) as exc_info:
        await coord._async_update_data()

    placeholders = exc_info.value.translation_placeholders or {}
    assert placeholders["code"] == "403"
    assert placeholders["detail"] == "Invalid Host"
    for secret in _all_secrets():
        assert secret not in str(placeholders)
        assert secret not in str(exc_info.value)


async def test_account_creation_uses_default_title_and_keeps_host_unique_id(hass):
    """新建账号条目使用非敏感 DEFAULT_NAME 作为标题，同时保留按 Host 去重的 unique_id."""
    city_ok = {
        "code": "200",
        "location": [
            {
                "id": "101",
                "name": "SampleCity",
                "lon": LON,
                "lat": LAT,
                "adm1": "Prov",
                "adm2": "City",
                "country": "CN",
            }
        ],
    }
    host_url = f"https://{PRIVATE_HOST}"
    with patch.object(QWeatherAPI, "city_lookup", new=AsyncMock(return_value=city_ok)):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: host_url,
                CONF_LOCATION_ID: f"{LON},{LAT}",
                CONF_USE_TOKEN: False,
                CONF_API_KEY: SECRET_API_KEY,
            },
        )

    assert result["type"] == "create_entry"
    assert result["title"] == DEFAULT_NAME
    assert PRIVATE_HOST not in result["title"]
    assert result["result"].unique_id == host_url


async def test_setup_entry_migrates_auto_host_title_and_preserves_custom_title(hass):
    """启动时自动将等于私有 Host 的条目 title 迁移为 DEFAULT_NAME，且不覆盖用户自定义标题."""
    host_url = f"https://{PRIVATE_HOST}"
    auto_entry = MockConfigEntry(
        domain=DOMAIN,
        title=host_url,
        data={CONF_USE_TOKEN: False, CONF_HOST: host_url, CONF_API_KEY: SECRET_API_KEY},
        entry_id="auto-host-entry",
    )
    auto_entry.add_to_hass(hass)

    custom_entry = MockConfigEntry(
        domain=DOMAIN,
        title="My Home Weather",
        data={CONF_USE_TOKEN: False, CONF_HOST: host_url, CONF_API_KEY: SECRET_API_KEY},
        entry_id="custom-title-entry",
    )
    custom_entry.add_to_hass(hass)

    with (
        patch("custom_components.qweather_pro.async_create_issue", new=MagicMock()),
        patch("custom_components.qweather_pro.async_delete_issue", new=MagicMock()),
        patch.object(QWeatherUpdateCoordinator, "async_load_cache", new=AsyncMock()),
        patch.object(
            QWeatherUpdateCoordinator, "async_config_entry_first_refresh", new=AsyncMock()
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", new=AsyncMock()),
    ):
        assert await async_setup_entry(hass, auto_entry) is True
        assert await async_setup_entry(hass, custom_entry) is True

    assert auto_entry.title == DEFAULT_NAME
    assert PRIVATE_HOST not in auto_entry.title
    assert custom_entry.title == "My Home Weather"


async def test_diagnostics_redacts_host_iss_coordinates_and_credentials():
    """诊断导出必须脱敏私有 Host、iss、精确坐标与全部认证凭据."""
    assert {
        CONF_API_KEY,
        CONF_PRIVATE_KEY,
        CONF_PROJECT_ID,
        CONF_KEY_ID,
        CONF_ISS,
        CONF_LOCATION_ID,
        "host",
        "title",
        "unique_id",
    }.issubset(TO_REDACT)

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=PRIVATE_HOST,
        unique_id=PRIVATE_HOST,
        data={
            "host": PRIVATE_HOST,
            CONF_API_KEY: SECRET_API_KEY,
            CONF_PRIVATE_KEY: "-----BEGIN PRIVATE KEY-----secret-----END PRIVATE KEY-----",
            CONF_PROJECT_ID: SECRET_PROJECT_ID,
            CONF_KEY_ID: SECRET_KEY_ID,
            CONF_ISS: SECRET_ISS,
            CONF_USE_TOKEN: True,
        },
        subentries_data=[
            {
                "subentry_type": SUBENTRY_TYPE_LOCATION,
                "title": "SampleCity",
                "unique_id": f"qw_{LON}_{LAT}",
                "data": {CONF_LOCATION_ID: f"{LON},{LAT}", "dailysteps": "7"},
            }
        ],
    )
    entry.runtime_data = SimpleNamespace(coordinators={})
    result = await async_get_config_entry_diagnostics(None, entry)

    assert result["entry"]["data"][CONF_API_KEY] == "**REDACTED**"
    assert result["entry"]["data"][CONF_PRIVATE_KEY] == "**REDACTED**"
    assert result["entry"]["data"][CONF_PROJECT_ID] == "**REDACTED**"
    assert result["entry"]["data"][CONF_KEY_ID] == "**REDACTED**"
    assert result["entry"]["data"][CONF_ISS] == "**REDACTED**"
    assert result["entry"]["data"]["host"] == "**REDACTED**"
    assert result["entry"]["subentries"][0]["data"][CONF_LOCATION_ID] == "**REDACTED**"
    assert result["entry"]["data"][CONF_USE_TOKEN] is True

    serialized = json.dumps(result)
    for secret in (*_all_secrets(), "BEGIN PRIVATE KEY"):
        assert secret not in serialized
