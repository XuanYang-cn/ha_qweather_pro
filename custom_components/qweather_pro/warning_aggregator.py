"""Dual-scope regional weather warning normalization and aggregation."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any, Literal

_LEVELS: dict[str, int] = {"blue": 1, "yellow": 2, "orange": 3, "red": 4}
_LEVEL_ALIASES: dict[str, str] = {
    "minor": "blue",
    "moderate": "yellow",
    "severe": "orange",
    "extreme": "red",
    "amber": "orange",
    "blue": "blue",
    "yellow": "yellow",
    "orange": "orange",
    "red": "red",
    "蓝": "blue",
    "蓝色": "blue",
    "黄": "yellow",
    "黄色": "yellow",
    "橙": "orange",
    "橙色": "orange",
    "红": "red",
    "红色": "red",
}
_TITLE_LEVELS: tuple[tuple[str, str], ...] = (
    ("红色", "red"),
    ("橙色", "orange"),
    ("黄色", "yellow"),
    ("蓝色", "blue"),
)
_CLEAR_STATUSES: frozenset[str] = frozenset(
    {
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
        "解除",
        "取消",
        "撤销",
        "终止",
    }
)
_CLEAR_TITLE = re.compile(
    r"(?:解除|取消|撤销|终止|\b(?:cancel(?:led|ed)?|revoked|terminated|all[- ]clear)\b)",
    re.IGNORECASE,
)

WarningSourceLevel = Literal["city", "district"]
WarningScope = Literal["city", "district", "other"]

_SCOPE_ALIASES: dict[str, WarningScope] = {
    "municipal": "city",
    "city": "city",
    "district": "district",
    "county": "district",
    "other": "other",
}


class WarningContractError(ValueError):
    """Raised when an applicable provider record cannot form a safe contract."""

    def __init__(self, message: str, *, error_code: str = "contract_error") -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True, slots=True)
class WarningJurisdiction:
    """Configured district and parent city scopes for dual-scope aggregation."""

    district_id: str
    district_name: str
    city_id: str
    city_name: str
    country: str
    longitude: str
    latitude: str
    city_longitude: str | None = None
    city_latitude: str | None = None

    @property
    def label(self) -> str:
        """Return the district-scoped administrative label."""
        return " · ".join(
            part for part in (self.district_name, self.city_name, self.country) if part
        )

    @property
    def jurisdiction_key(self) -> str:
        """Return a stable, non-localized key identifying this jurisdiction pair."""
        return f"{self.district_id}:{self.city_id}"

    def label_for_source(self, source_level: WarningSourceLevel) -> str:
        """Return the configured administrative label for one provider source."""
        if source_level == "city":
            return " · ".join(part for part in (self.city_name, self.country) if part)
        if source_level == "district":
            return self.label
        raise ValueError(f"Unknown warning source level: {source_level}")

    def as_dict(self) -> dict[str, str]:
        """Serialize jurisdiction into a JSON-safe mapping."""
        data: dict[str, str] = {
            "district_id": self.district_id,
            "district_name": self.district_name,
            "city_id": self.city_id,
            "city_name": self.city_name,
            "country": self.country,
            "longitude": self.longitude,
            "latitude": self.latitude,
        }
        if self.city_longitude is not None:
            data["city_longitude"] = self.city_longitude
        if self.city_latitude is not None:
            data["city_latitude"] = self.city_latitude
        return data

    @classmethod
    def from_mapping(cls, raw: object) -> WarningJurisdiction | None:
        """Build a WarningJurisdiction from stored subentry config, or None if absent/incomplete."""
        if not isinstance(raw, Mapping):
            return None
        required_keys = (
            "district_id",
            "district_name",
            "city_id",
            "city_name",
            "country",
            "longitude",
            "latitude",
        )
        parsed: dict[str, str] = {}
        for key in required_keys:
            text = _optional_text(raw.get(key))
            if text is None:
                return None
            parsed[key] = text
        return cls(
            district_id=parsed["district_id"],
            district_name=parsed["district_name"],
            city_id=parsed["city_id"],
            city_name=parsed["city_name"],
            country=parsed["country"],
            longitude=parsed["longitude"],
            latitude=parsed["latitude"],
            city_longitude=_optional_text(raw.get("city_longitude")),
            city_latitude=_optional_text(raw.get("city_latitude")),
        )


@dataclass(frozen=True, slots=True)
class _WarningEvent:
    """One latest provider event for a source-level and hazard pair."""

    source_level: WarningSourceLevel
    hazard_id: str
    hazard_name: str
    issued_at: datetime
    active_warning: dict[str, Any] | None


def _optional_text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _required_text(value: object, field: str, *, error_code: str) -> str:
    text = _optional_text(value)
    if text is not None:
        return text
    raise WarningContractError(
        f"Warning record has no reliable {field}",
        error_code=error_code,
    )


def _required_provider_time(
    value: object,
    field: str,
    *,
    missing_code: str,
    invalid_code: str,
) -> tuple[str, datetime]:
    text = _required_text(value, field, error_code=missing_code)
    try:
        timestamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as err:
        raise WarningContractError(
            f"Warning record has an invalid {field}",
            error_code=invalid_code,
        ) from err
    if timestamp.tzinfo is None:
        raise WarningContractError(
            f"Warning record has an invalid {field}",
            error_code=invalid_code,
        )
    return text, timestamp


def _optional_provider_time(
    value: object,
    field: str,
    *,
    invalid_code: str,
) -> tuple[str | None, datetime | None]:
    """Parse an optional timestamp: None/blank -> (None, None); malformed present value raises."""
    if value is None:
        return None, None
    if isinstance(value, str) and not value.strip():
        return None, None
    if not isinstance(value, str):
        raise WarningContractError(
            f"Warning record has an invalid {field}",
            error_code=invalid_code,
        )
    text = value.strip()
    try:
        timestamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as err:
        raise WarningContractError(
            f"Warning record has an invalid {field}",
            error_code=invalid_code,
        ) from err
    if timestamp.tzinfo is None:
        raise WarningContractError(
            f"Warning record has an invalid {field}",
            error_code=invalid_code,
        )
    return text, timestamp


def _first_present(record: Mapping[str, Any], *names: str) -> object:
    """Return the first non-None, non-blank value among candidate keys, preserving malformed non-strings."""
    for name in names:
        if name not in record:
            continue
        value = record[name]
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _first_text(record: Mapping[str, Any], *names: str) -> str | None:
    for name in names:
        value = _optional_text(record.get(name))
        if value is not None:
            return value
    return None


def _extract_state_tokens(value: object) -> set[str]:
    """Extract normalized lifecycle tokens from either a string or V1 {code, name} mapping."""
    tokens: set[str] = set()
    if isinstance(value, str):
        text = value.strip().casefold()
        if text:
            tokens.add(text)
    elif isinstance(value, Mapping):
        for key in ("code", "name", "type", "status"):
            sub = value.get(key)
            if isinstance(sub, str) and sub.strip():
                tokens.add(sub.strip().casefold())
    return tokens


def _event_type(record: Mapping[str, Any]) -> tuple[str, str]:
    event_type = record.get("eventType")
    if isinstance(event_type, Mapping):
        code = _first_text(event_type, "id", "code")
        name = _first_text(event_type, "name")
    else:
        code = None
        name = None
    code = code or _first_text(record, "eventCode", "typeCode", "type_id", "type")
    name = name or _first_text(record, "typeName", "type")
    if name is None:
        raise WarningContractError(
            "Warning record has no reliable hazard name",
            error_code="missing_hazard_name",
        )
    return code or f"provider-name:{name.casefold()}", name


def _normal_level(value: object) -> str | None:
    if isinstance(value, Mapping):
        value = value.get("code") or value.get("name")
    text = _optional_text(value)
    if text is None:
        return None
    return _LEVEL_ALIASES.get(text.casefold())


def _warning_level(record: Mapping[str, Any], title: str) -> str:
    for field in ("severityColor", "levelColor", "color", "severity", "level", "levelCode"):
        level = _normal_level(record.get(field))
        if level is not None:
            return level
    for marker, level in _TITLE_LEVELS:
        if marker in title:
            return level
    raise WarningContractError(
        "Warning record has no reliable level",
        error_code="missing_level",
    )


def _is_clear(record: Mapping[str, Any], title: str) -> bool:
    tokens = (
        _extract_state_tokens(record.get("messageType"))
        | _extract_state_tokens(record.get("status"))
        | _extract_state_tokens(record.get("warningStatus"))
    )
    if tokens & _CLEAR_STATUSES:
        return True
    return bool(_CLEAR_TITLE.search(title))


def _normalize_event(
    record: Mapping[str, Any],
    *,
    source_level: WarningSourceLevel,
    jurisdiction: WarningJurisdiction,
    now: datetime,
) -> _WarningEvent:
    hazard_id, hazard_name = _event_type(record)
    title = _optional_text(record.get("headline") or record.get("title"))
    issued, issued_at = _required_provider_time(
        _first_present(record, "issuedTime", "pubTime"),
        "issued time",
        missing_code="missing_issued_time",
        invalid_code="invalid_issued_time",
    )
    if _is_clear(record, title or ""):
        return _WarningEvent(source_level, hazard_id, hazard_name, issued_at, None)
    if title is None:
        raise WarningContractError(
            "Warning record has no reliable title",
            error_code="missing_title",
        )

    effective, _ = _optional_provider_time(
        _first_present(record, "effectiveTime", "startTime"),
        "effective time",
        invalid_code="invalid_effective_time",
    )
    expires, expires_at = _optional_provider_time(
        _first_present(record, "expireTime", "endTime"),
        "expiry time",
        invalid_code="invalid_expire_time",
    )
    if expires_at is not None and expires_at <= now:
        return _WarningEvent(source_level, hazard_id, hazard_name, issued_at, None)

    active_warning: dict[str, Any] = {
        "hazard_id": hazard_id,
        "hazard_name": hazard_name,
        "level": _warning_level(record, title),
        "source_level": source_level,
        "jurisdiction": jurisdiction.label_for_source(source_level),
        "issued": issued,
        "effective": effective,
        "expires": expires,
        "title": title,
        "text": _required_text(
            _first_present(record, "description", "text"),
            "text",
            error_code="missing_text",
        ),
        "instruction": _first_text(record, "instruction", "defense"),
        "sender": _first_text(record, "senderName", "sender"),
        "source": "QWeather",
    }
    return _WarningEvent(source_level, hazard_id, hazard_name, issued_at, active_warning)


def _location_mapping(record: Mapping[str, Any]) -> Mapping[str, Any]:
    for key in ("location", "area", "administrativeArea"):
        value = record.get(key)
        if isinstance(value, Mapping):
            return value
    return {}


def _location_text(
    record: Mapping[str, Any],
    location: Mapping[str, Any],
    *names: str,
) -> str | None:
    return _first_text(location, *names) or _first_text(record, *names)


def _same_place(left: str | None, right: str) -> bool:
    return left is not None and left.casefold() == right.casefold()


def _published_scope(record: Mapping[str, Any]) -> WarningScope | None:
    scope = _optional_text(record.get("scope") or record.get("administrativeLevel"))
    if scope is None:
        location = _location_mapping(record)
        scope = _optional_text(location.get("scope") or location.get("level"))
    if scope is None:
        return None
    try:
        return _SCOPE_ALIASES[scope.casefold()]
    except KeyError as err:
        raise WarningContractError(
            "Warning record has no reliable jurisdiction",
            error_code="invalid_scope",
        ) from err


def _identified_scope(
    record: Mapping[str, Any], jurisdiction: WarningJurisdiction
) -> WarningScope | None:
    """Identify an alert's administrative scope from structured location fields only.

    Never reads top-level record['id'] (alert serial ID), and returns 'other' for
    explicitly unmatched structured location IDs or names before parent-city fallback.
    """
    location = _location_mapping(record)
    # Only read generic 'id'/'name' inside nested location objects, never top-level alert serial ID.
    location_id = _first_text(location, "locationId", "areaId", "id") or _first_text(
        record, "locationId", "areaId"
    )
    location_name = _first_text(location, "locationName", "areaName", "name") or _first_text(
        record, "locationName", "areaName"
    )
    city_id = _location_text(record, location, "cityId", "parentId")
    city_name = _location_text(record, location, "cityName", "adm2")
    country = _location_text(record, location, "country", "countryName")

    if country is not None and not _same_place(country, jurisdiction.country):
        return "other"

    if location_id is not None:
        if _same_place(location_id, jurisdiction.district_id):
            if city_id is not None and not _same_place(city_id, jurisdiction.city_id):
                return "other"
            if city_name is not None and not _same_place(city_name, jurisdiction.city_name):
                return "other"
            return "district"
        if _same_place(location_id, jurisdiction.city_id):
            if city_id is not None and not _same_place(city_id, jurisdiction.city_id):
                return "other"
            if city_name is not None and not _same_place(city_name, jurisdiction.city_name):
                return "other"
            return "city"
        return "other"

    if location_name is not None:
        if _same_place(location_name, jurisdiction.district_name):
            if city_id is not None and not _same_place(city_id, jurisdiction.city_id):
                return "other"
            if city_name is not None and not _same_place(city_name, jurisdiction.city_name):
                return "other"
            return "district"
        if _same_place(location_name, jurisdiction.city_name):
            if city_id is not None and not _same_place(city_id, jurisdiction.city_id):
                return "other"
            return "city"
        return "other"

    if city_id is not None:
        if not _same_place(city_id, jurisdiction.city_id):
            return "other"
        if city_name is not None and not _same_place(city_name, jurisdiction.city_name):
            return "other"
        return "city"

    if city_name is not None:
        return "city" if _same_place(city_name, jurisdiction.city_name) else "other"

    return None


def _scope_for_record(
    record: Mapping[str, Any], jurisdiction: WarningJurisdiction
) -> WarningScope:
    """Classify a provider alert from declared and identified structured scope fields."""
    declared_scope = _published_scope(record)
    identified_scope = _identified_scope(record, jurisdiction)
    if declared_scope == "other" or identified_scope == "other":
        return "other"
    if declared_scope is None and identified_scope is None:
        raise WarningContractError(
            "Warning record has no reliable jurisdiction",
            error_code="missing_jurisdiction",
        )
    if identified_scope is not None:
        if declared_scope is not None and declared_scope != identified_scope:
            raise WarningContractError(
                "Warning record has conflicting jurisdiction",
                error_code="conflicting_jurisdiction",
            )
        return identified_scope
    raise WarningContractError(
        "Warning record has no reliable jurisdiction",
        error_code="missing_jurisdiction",
    )


def alerts_for_configured_source(
    alerts: object,
    jurisdiction: WarningJurisdiction,
    expected_source: WarningSourceLevel,
) -> list[Mapping[str, Any]]:
    """Validate optional record jurisdiction against an explicitly scoped request."""
    if not isinstance(alerts, list):
        raise WarningContractError(
            "Warning provider response has no alert list",
            error_code="invalid_alert_list",
        )
    accepted: list[Mapping[str, Any]] = []
    for record in alerts:
        if not isinstance(record, Mapping):
            raise WarningContractError(
                "Warning provider response contains an invalid record",
                error_code="invalid_alert_record",
            )
        declared_scope = _published_scope(record)
        identified_scope = _identified_scope(record, jurisdiction)
        if declared_scope is None and identified_scope is None:
            accepted.append(record)
            continue
        scope = _scope_for_record(record, jurisdiction)
        if scope == "other":
            continue
        if scope != expected_source:
            raise WarningContractError(
                "Warning record does not match its source request",
                error_code="source_scope_mismatch",
            )
        accepted.append(record)
    return accepted


def _current_source_warnings(
    alerts: object,
    *,
    source_level: WarningSourceLevel,
    jurisdiction: WarningJurisdiction,
    now: datetime,
) -> dict[str, dict[str, Any]]:
    scoped_alerts = alerts_for_configured_source(alerts, jurisdiction, source_level)
    latest: dict[str, tuple[datetime, int, _WarningEvent]] = {}
    for index, record in enumerate(scoped_alerts):
        event = _normalize_event(
            record,
            source_level=source_level,
            jurisdiction=jurisdiction,
            now=now,
        )
        candidate = (event.issued_at, index, event)
        if event.hazard_id not in latest or candidate[:2] > latest[event.hazard_id][:2]:
            latest[event.hazard_id] = candidate
    return {
        hazard_id: event.active_warning
        for hazard_id, (_, _, event) in latest.items()
        if event.active_warning is not None
    }


def _effective_warning(sources: list[dict[str, Any]]) -> dict[str, Any]:
    winner = sources[0]
    for candidate in sources[1:]:
        candidate_rank = _LEVELS[candidate["level"]]
        winner_rank = _LEVELS[winner["level"]]
        if candidate_rank > winner_rank or (
            candidate_rank == winner_rank and candidate["source_level"] == "city"
        ):
            winner = candidate
    return {**winner, "source_count": len(sources)}


def _source_snapshot(warnings: dict[str, dict[str, Any]]) -> dict[str, Any]:
    ordered_warnings = [warnings[hazard_id] for hazard_id in sorted(warnings)]
    return {
        "state": "active" if ordered_warnings else "clear",
        "warnings": ordered_warnings,
    }


def _latest_issued(warnings: list[dict[str, Any]]) -> str:
    """Return the chronologically latest already-validated provider issue time."""
    return max(
        warnings,
        key=lambda warning: datetime.fromisoformat(
            str(warning["issued"]).replace("Z", "+00:00")
        ),
    )["issued"]


def build_regional_warning_contract(
    jurisdiction: WarningJurisdiction,
    *,
    city_alerts: object,
    district_alerts: object,
    now: datetime,
) -> dict[str, Any]:
    """Return one atomic dual-scope warning contract from city and district alerts."""
    if now.tzinfo is None:
        raise ValueError("A regional warning contract requires an aware clock")
    city = _current_source_warnings(
        city_alerts,
        source_level="city",
        jurisdiction=jurisdiction,
        now=now,
    )
    district = _current_source_warnings(
        district_alerts,
        source_level="district",
        jurisdiction=jurisdiction,
        now=now,
    )
    source_by_hazard: dict[str, list[dict[str, Any]]] = {}
    for source_warnings in (city, district):
        for hazard_id, warning in source_warnings.items():
            source_by_hazard.setdefault(hazard_id, []).append(warning)

    effective = [
        _effective_warning(source_by_hazard[hazard_id])
        for hazard_id in sorted(source_by_hazard)
    ]
    recent_changes = {
        hazard_id: _latest_issued(warnings)
        for hazard_id, warnings in source_by_hazard.items()
    }
    return {
        "state": "active" if effective else "clear",
        "jurisdiction": jurisdiction.label,
        "effective_warnings": effective,
        "sources": {
            "city": _source_snapshot(city),
            "district": _source_snapshot(district),
        },
        "recent_changes": recent_changes,
        "history": [],
        "published_at": now.isoformat(),
    }


def _is_normalized_warning_expired(warning: Mapping[str, Any], now: datetime) -> bool:
    """Return True when a normalized warning has a valid aware expires <= now."""
    expires = warning.get("expires")
    if not isinstance(expires, str) or not expires.strip():
        return False
    try:
        parsed = datetime.fromisoformat(expires.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    return parsed <= now


def reevaluate_regional_warning_contract(
    contract: Mapping[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Re-filter expired source warnings in a cached dual-scope contract and re-select winners."""
    if now.tzinfo is None:
        raise ValueError("Re-evaluating a regional warning contract requires an aware clock")
    sources_raw = contract.get("sources")
    if not isinstance(sources_raw, Mapping):
        return dict(contract)

    filtered_sources: dict[WarningSourceLevel, dict[str, dict[str, Any]]] = {
        "city": {},
        "district": {},
    }
    for source_level in ("city", "district"):
        src = sources_raw.get(source_level)
        raw_warnings = src.get("warnings") if isinstance(src, Mapping) else None
        if not isinstance(raw_warnings, list):
            continue
        for item in raw_warnings:
            if not isinstance(item, Mapping):
                continue
            hazard_id = item.get("hazard_id")
            if not isinstance(hazard_id, str) or not hazard_id:
                continue
            if _is_normalized_warning_expired(item, now):
                continue
            filtered_sources[source_level][hazard_id] = dict(item)

    source_by_hazard: dict[str, list[dict[str, Any]]] = {}
    for source_level in ("city", "district"):
        for hazard_id, warning in filtered_sources[source_level].items():
            source_by_hazard.setdefault(hazard_id, []).append(warning)

    effective = [
        _effective_warning(source_by_hazard[hazard_id])
        for hazard_id in sorted(source_by_hazard)
    ]
    recent_changes = {
        hazard_id: _latest_issued(warnings)
        for hazard_id, warnings in source_by_hazard.items()
    }
    return {
        **dict(contract),
        "state": "active" if effective else "clear",
        "effective_warnings": effective,
        "sources": {
            "city": _source_snapshot(filtered_sources["city"]),
            "district": _source_snapshot(filtered_sources["district"]),
        },
        "recent_changes": recent_changes,
    }


def resolve_jurisdiction_from_lookup(
    coords: str,
    district_locations: list[Mapping[str, Any]],
    city_locations: list[Mapping[str, Any]],
) -> WarningJurisdiction | None:
    """Build a WarningJurisdiction from district and parent-city lookup results."""
    if not district_locations or not city_locations:
        return None
    district = district_locations[0]
    if not isinstance(district, Mapping):
        return None
    district_id = _optional_text(district.get("id"))
    district_name = _optional_text(district.get("name"))
    city_name = _optional_text(district.get("adm2"))
    adm1 = _optional_text(district.get("adm1"))
    country = _optional_text(district.get("country"))
    if not (district_id and district_name and city_name and country):
        return None
    city = next(
        (
            loc
            for loc in city_locations
            if isinstance(loc, Mapping)
            and _same_place(_optional_text(loc.get("name")), city_name)
            and (adm1 is None or _same_place(_optional_text(loc.get("adm1")), adm1))
            and (
                _optional_text(loc.get("adm2")) is None
                or _same_place(_optional_text(loc.get("adm2")), city_name)
            )
            and _same_place(_optional_text(loc.get("country")), country)
        ),
        None,
    )
    if city is None:
        return None
    city_id = _optional_text(city.get("id"))
    if not city_id:
        return None
    parts = [c.strip() for c in coords.split(",")]
    if len(parts) != 2:
        return None
    lon, lat = parts
    try:
        city_lon = f"{round(float(city['lon']), 2)}" if city.get("lon") is not None else None
        city_lat = f"{round(float(city['lat']), 2)}" if city.get("lat") is not None else None
    except (TypeError, ValueError):
        city_lon, city_lat = None, None
    return WarningJurisdiction(
        district_id=district_id,
        district_name=district_name,
        city_id=city_id,
        city_name=city_name,
        country=country,
        longitude=lon,
        latitude=lat,
        city_longitude=city_lon,
        city_latitude=city_lat,
    )
