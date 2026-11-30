"""Provider client construction for QWeather Pro."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import QWeatherAPI
from .const import (
    CONF_KEY_ID,
    CONF_PRIVATE_KEY,
    CONF_PROJECT_ID,
    CONF_USE_TOKEN,
)


class JWTConfigurationError(ValueError):
    """Raised when an entry cannot use the fork's JWT-only provider path."""


class NationwideWarningClient(Protocol):
    """Baseline seam for the required isolated China Weather provider client."""

    async def async_fetch_active_warnings(self) -> dict[str, Any]:
        """Return one provider snapshot."""


class QWeatherClient(Protocol):
    """QWeather endpoints consumed by the first fork version."""

    async def city_lookup(self, location: str, lang: str) -> dict[str, Any]: ...

    async def get_weather_now(self, lat: str, lon: str, lang: str) -> dict[str, Any]: ...

    async def get_forecast(
        self, lat: str, lon: str, days: str, lang: str
    ) -> dict[str, Any]: ...

    async def get_hourly(
        self, lat: str, lon: str, hours: str, lang: str
    ) -> dict[str, Any]: ...

    async def get_warning_v1(self, lat: str, lon: str, lang: str) -> dict[str, Any]: ...

    async def get_air_v1(self, lat: str, lon: str, lang: str) -> dict[str, Any]: ...

    async def get_indices(self, lat: str, lon: str, lang: str) -> dict[str, Any]: ...


class ChinaWeatherWarningClient:
    """Read the public China Weather nationwide active-warning feed."""

    _URL = "https://product.weather.com.cn/alarm/grepalarm_cn.php"
    _FILENAME = re.compile(
        r"[A-Za-z0-9][A-Za-z0-9_-]*-(?P<issued>[0-9]{14})-[0-9]{2}(?P<level>[0-9]{2})\.html"
    )
    _LEVEL_CODES = {"01": "blue", "02": "yellow", "03": "orange", "04": "red"}
    _TITLE_COLORS = {"蓝": "blue", "黄": "yellow", "橙": "orange", "红": "red"}
    _SOURCE_ZONE = timezone(timedelta(hours=8))

    def __init__(self, session: ClientSession) -> None:
        """Use Home Assistant's shared client session without QWeather credentials."""
        self._session = session

    @classmethod
    def _decode_active_warning(
        cls, record: list[Any], filename: re.Match[str],
    ) -> dict[str, Any]:
        """Read a grepalarm row; the filename uses China Weather's local time."""
        region, _, lon, lat, alarm_id, _, title = record
        if not all(
            isinstance(value, str) and value.strip() for value in (region, alarm_id, title)
        ):
            raise ValueError("China Weather active warning was missing an ID, region or title")
        try:
            valid_point = -180 <= float(lon) <= 180 and -90 <= float(lat) <= 90
        except (TypeError, ValueError, OverflowError):
            valid_point = False
        if not valid_point or isinstance(lon, bool) or isinstance(lat, bool):
            raise ValueError("China Weather active warning had invalid coordinates")

        issued = datetime.strptime(filename["issued"], "%Y%m%d%H%M%S")
        headline = title.rpartition("发布")[2].removeprefix(region).strip()
        hazard = re.split(r"[（(]?(?:[蓝黄橙红]色|预警)", headline, maxsplit=1)[0]
        hazard = re.split(r"变更为|升级为|降级为|解除|更新", hazard)[-1].strip()
        if not hazard:
            raise ValueError("China Weather active warning title had no signal type")
        level = cls._LEVEL_CODES.get(filename["level"])
        if level is None:
            color = re.search(r"([蓝黄橙红])色", headline)
            level = cls._TITLE_COLORS[color[1]] if color else "unknown"
        return {
            "alarmId": alarm_id,
            "provinceName": region,
            "title": title,
            "issueTime": issued.replace(tzinfo=cls._SOURCE_ZONE).isoformat(),
            "signallevel": level,
            "signaltype": hazard,
        }

    @classmethod
    def _decode_warning(cls, record: object) -> dict[str, Any]:
        """Decode named, active-feed and legacy positional warnings."""
        if isinstance(record, Mapping):
            if not any(
                isinstance(value, (str, int)) and not isinstance(value, bool)
                and str(value).strip()
                for key in (
                    "alarmId", "id", "warningId", "title", "headline", "signaltype",
                    "type", "typeName", "eventType", "region", "regionName",
                    "provinceName", "province", "areaName",
                )
                if (value := record.get(key)) is not None
            ):
                raise ValueError("China Weather warning record had no warning fields")
            return dict(record)
        if (
            not isinstance(record, list) or len(record) != 7
            or not isinstance(record[1], str) or not record[1].strip()
        ):
            raise ValueError("China Weather warning record had an unknown shape")
        filename = cls._FILENAME.fullmatch(record[1])
        if filename:
            return cls._decode_active_warning(record, filename)

        # A legacy row has an issue timestamp in the longitude position.
        if record[1].endswith(".html") or not isinstance(record[2], str):
            raise ValueError("China Weather warning record had an unknown shape")
        datetime.fromisoformat(record[2])
        return {
            "alarmId": record[0],
            "title": record[1],
            "issueTime": record[2],
            "senderName": record[3],
            "signaltype": record[4],
            "signallevel": record[5],
            "provinceName": record[6],
        }

    @classmethod
    def _parse_feed(cls, body: str) -> dict[str, Any]:
        """Parse JSON, optionally wrapped in the provider's one known assignment."""
        body = body.strip().removeprefix("\ufeff").lstrip()
        assignment = re.match(r"var\s+alarminfo\s*=\s*", body)
        if assignment:
            body = body[assignment.end():].removesuffix(";")
        payload = json.loads(body)
        if isinstance(payload, list):
            return {"warnings": [cls._decode_warning(record) for record in payload]}
        if not isinstance(payload, Mapping):
            raise ValueError("China Weather returned a non-object warning feed")
        raw_warnings = payload.get(
            "warnings",
            payload.get("alerts", payload.get("data")),
        )
        if not isinstance(raw_warnings, list):
            raise ValueError("China Weather warning feed did not contain a list")
        if "count" in payload:
            count = str(payload["count"]).strip()
            if not count.isdecimal() or int(count) != len(raw_warnings):
                raise ValueError("China Weather warning count did not match the feed")
        return {
            "source": "China Weather",
            "updateTime": payload.get("updateTime") or payload.get("publishTime"),
            "warnings": [cls._decode_warning(record) for record in raw_warnings],
        }

    async def async_fetch_active_warnings(self) -> dict[str, Any]:
        """Return a narrow snapshot for the isolated nationwide coordinator."""
        async with asyncio.timeout(15):
            async with self._session.get(
                self._URL,
                headers={"Referer": "https://www.weather.com.cn/"},
                raise_for_status=True,
            ) as response:
                return self._parse_feed(await response.text())


@dataclass(frozen=True, slots=True)
class ProviderClients:
    """All provider clients owned by one qweather_pro config entry."""

    qweather: QWeatherClient
    nationwide_warnings: NationwideWarningClient


def create_qweather_client(
    hass: HomeAssistant,
    config_data: Mapping[str, Any],
) -> QWeatherAPI:
    """Create the JWT-only QWeather client from private entry data."""
    configured_host = config_data.get(CONF_HOST)
    project_id = config_data.get(CONF_PROJECT_ID)
    key_id = config_data.get(CONF_KEY_ID)
    private_key = config_data.get(CONF_PRIVATE_KEY)
    if (
        config_data.get(CONF_USE_TOKEN) is not True
        or not all(
            isinstance(value, str) and value.strip()
            for value in (configured_host, project_id, key_id, private_key)
        )
    ):
        raise JWTConfigurationError(
            "QWeather Pro requires a JWT/Ed25519 credential configuration"
        )

    return QWeatherAPI(
        session=async_get_clientsession(hass),
        project_id=project_id.strip(),
        key_id=key_id.strip(),
        private_key=private_key,
        host=configured_host.strip(),
    )


def create_provider_clients(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> ProviderClients:
    """Create production provider clients without exposing credentials."""
    return ProviderClients(
        qweather=create_qweather_client(hass, entry.data),
        nationwide_warnings=ChinaWeatherWarningClient(async_get_clientsession(hass)),
    )
