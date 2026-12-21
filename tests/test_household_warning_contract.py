"""Synthetic contract tests for household-effective local warnings."""

from datetime import datetime

import pytest

from custom_components.qweather_pro.household_warnings import (
    WarningContractError,
    WarningJurisdiction,
    alerts_for_configured_source,
    build_household_warning_contract,
)


JURISDICTION = WarningJurisdiction(
    district_id="synthetic-district",
    district_name="Synthetic District",
    city_id="synthetic-city",
    city_name="Synthetic City",
    country="Synthetic Country",
    longitude="120.00",
    latitude="30.00",
)
NOW = datetime.fromisoformat("2026-07-14T08:30:00+08:00")


def _location(scope: str) -> dict[str, str]:
    if scope == "city":
        return {
            "id": JURISDICTION.city_id,
            "name": JURISDICTION.city_name,
            "country": JURISDICTION.country,
        }
    if scope == "district":
        return {
            "id": JURISDICTION.district_id,
            "name": JURISDICTION.district_name,
            "cityId": JURISDICTION.city_id,
            "cityName": JURISDICTION.city_name,
            "country": JURISDICTION.country,
        }
    return {
        "id": "synthetic-other-district",
        "name": "Synthetic Other District",
        "cityId": JURISDICTION.city_id,
        "cityName": JURISDICTION.city_name,
        "country": JURISDICTION.country,
    }


def _warning(
    *,
    warning_id: str = "rain-city",
    hazard_code: str = "rain",
    hazard_name: str = "暴雨",
    level: str | None = "yellow",
    title: str = "暴雨黄色预警",
    issued: str = "2026-07-14T08:00:00+08:00",
    status: str = "active",
    scope: str = "city",
) -> dict[str, object]:
    warning: dict[str, object] = {
        "id": warning_id,
        "eventType": {"id": hazard_code, "name": hazard_name},
        "headline": title,
        "description": f"{title} 正文",
        "instruction": "合成防御指南",
        "senderName": "Synthetic Meteorological Service",
        "issuedTime": issued,
        "effectiveTime": issued,
        "expireTime": "2026-07-14T12:00:00+08:00",
        "status": status,
        "administrativeLevel": scope,
        "location": _location(scope),
    }
    if level is not None:
        warning["severity"] = level
    return warning


def test_higher_district_level_wins_while_sources_stay_independently_visible() -> None:
    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[_warning(warning_id="rain-city", level="yellow")],
        district_alerts=[
            _warning(warning_id="rain-district", level="red", scope="district")
        ],
        now=NOW,
    )

    warning = contract["effective_warnings"][0]
    assert contract["state"] == "active"
    assert contract["jurisdiction"] == "Synthetic District · Synthetic City · Synthetic Country"
    assert warning["hazard_id"] == "rain"
    assert warning["level"] == "red"
    assert warning["source_level"] == "district"
    assert warning["source_count"] == 2
    assert contract["sources"]["city"]["state"] == "active"
    assert contract["sources"]["district"]["state"] == "active"
    assert contract["recent_changes"] == {"rain": "2026-07-14T08:00:00+08:00"}


def test_equal_levels_prefer_the_city_source() -> None:
    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[_warning(level="yellow")],
        district_alerts=[_warning(level="yellow", scope="district")],
        now=NOW,
    )

    assert contract["effective_warnings"][0]["source_level"] == "city"


@pytest.mark.parametrize("source_level", ["city", "district"])
def test_a_single_source_remains_the_effective_warning(source_level: str) -> None:
    city_alerts = [_warning()] if source_level == "city" else []
    district_alerts = [
        _warning(scope="district")
    ] if source_level == "district" else []

    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=city_alerts,
        district_alerts=district_alerts,
        now=NOW,
    )

    assert contract["effective_warnings"][0]["source_level"] == source_level
    other_source = "district" if source_level == "city" else "city"
    assert contract["sources"][other_source] == {"state": "clear", "warnings": []}


def test_latest_source_event_replaces_prior_level_and_content() -> None:
    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[
            _warning(level="blue", title="暴雨蓝色预警"),
            _warning(
                level="yellow",
                title="暴雨黄色预警（升级）",
                issued="2026-07-14T08:15:00+08:00",
            ),
            _warning(
                level="blue",
                title="暴雨蓝色预警（降级）",
                issued="2026-07-14T08:20:00+08:00",
            ),
        ],
        district_alerts=[],
        now=NOW,
    )

    warning = contract["effective_warnings"][0]
    assert warning["level"] == "blue"
    assert warning["title"] == "暴雨蓝色预警（降级）"
    assert contract["recent_changes"] == {"rain": "2026-07-14T08:20:00+08:00"}


def test_explicit_clear_ends_one_source_without_ending_the_other() -> None:
    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[
            _warning(level="yellow"),
            _warning(
                level=None,
                title="暴雨预警解除",
                issued="2026-07-14T08:15:00+08:00",
                status="cancelled",
            ),
        ],
        district_alerts=[_warning(level="blue", scope="district")],
        now=NOW,
    )

    assert contract["effective_warnings"][0]["source_level"] == "district"
    assert contract["sources"]["city"] == {"state": "clear", "warnings": []}
    assert contract["sources"]["district"]["warnings"][0]["level"] == "blue"


def test_expired_events_and_a_successful_empty_snapshot_are_clear() -> None:
    expired = _warning()
    expired["expireTime"] = "2026-07-14T08:00:00+08:00"
    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[expired],
        district_alerts=[],
        now=NOW,
    )

    assert contract["state"] == "clear"
    assert contract["sources"] == {
        "city": {"state": "clear", "warnings": []},
        "district": {"state": "clear", "warnings": []},
    }


def test_title_level_is_a_controlled_fallback_when_structured_level_is_missing() -> None:
    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[_warning(level=None, title="暴雨橙色预警")],
        district_alerts=[],
        now=NOW,
    )

    assert contract["effective_warnings"][0]["level"] == "orange"


def test_provider_type_is_used_as_a_stable_hazard_code_before_name_fallback() -> None:
    warning = _warning()
    warning.pop("eventType")
    warning["type"] = "rain-event"
    warning["typeName"] = "Localized rain name"

    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[warning],
        district_alerts=[],
        now=NOW,
    )

    assert contract["effective_warnings"][0]["hazard_id"] == "rain-event"
    assert contract["effective_warnings"][0]["hazard_name"] == "Localized rain name"


def test_missing_optional_warning_fields_succeed_with_none_values() -> None:
    warning = _warning()
    for field in ("instruction", "senderName", "effectiveTime", "expireTime"):
        warning.pop(field)

    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[warning],
        district_alerts=[],
        now=NOW,
    )

    assert contract["state"] == "active"
    published = contract["effective_warnings"][0]
    assert published["hazard_id"] == "rain"
    assert published["level"] == "yellow"
    assert published["instruction"] is None
    assert published["sender"] is None
    assert published["effective"] is None
    assert published["expires"] is None


def test_blank_optional_warning_fields_normalize_to_none() -> None:
    warning = _warning()
    warning["instruction"] = "   "
    warning["senderName"] = ""
    warning["effectiveTime"] = None
    warning["expireTime"] = "  "

    contract = build_household_warning_contract(
        JURISDICTION,
        city_alerts=[warning],
        district_alerts=[],
        now=NOW,
    )

    published = contract["effective_warnings"][0]
    assert published["instruction"] is None
    assert published["sender"] is None
    assert published["effective"] is None
    assert published["expires"] is None


@pytest.mark.parametrize(
    ("warning", "expected_code"),
    [
        (_warning(level=None, title="暴雨预警"), "missing_level"),
        (_warning(hazard_code="", hazard_name=""), "missing_hazard_name"),
        ({**_warning(), "issuedTime": "not-a-time"}, "invalid_issued_time"),
        ({**_warning(), "effectiveTime": "not-a-time"}, "invalid_effective_time"),
        ({**_warning(), "effectiveTime": "2026-07-14T08:00:00"}, "invalid_effective_time"),
        ({**_warning(), "expireTime": "not-a-time"}, "invalid_expire_time"),
        ({**_warning(), "expireTime": "2026-07-14T12:00:00"}, "invalid_expire_time"),
        ({**_warning(), "description": "   "}, "missing_text"),
    ],
)
def test_any_unusable_applicable_record_rejects_the_whole_contract(
    warning, expected_code: str
) -> None:
    with pytest.raises(WarningContractError) as exc_info:
        build_household_warning_contract(
            JURISDICTION,
            city_alerts=[warning],
            district_alerts=[],
            now=NOW,
        )
    assert exc_info.value.error_code == expected_code


def test_top_level_alert_id_is_never_treated_as_a_foreign_location_id() -> None:
    by_name = _warning(warning_id="alert-serial-999999")
    by_name.pop("administrativeLevel")
    by_name.pop("location")
    by_name["name"] = JURISDICTION.district_name

    by_adm2 = _warning(warning_id="alert-serial-888888")
    by_adm2.pop("administrativeLevel")
    by_adm2.pop("location")
    by_adm2["adm2"] = JURISDICTION.city_name

    by_nested_name = _warning(warning_id="alert-serial-777777")
    by_nested_name.pop("administrativeLevel")
    by_nested_name["location"] = {"name": JURISDICTION.district_name}

    by_record_location_id = _warning(warning_id="alert-serial-666666")
    by_record_location_id.pop("administrativeLevel")
    by_record_location_id.pop("location")
    by_record_location_id["locationId"] = JURISDICTION.city_id

    assert alerts_for_configured_source([by_name, by_nested_name], JURISDICTION, "district") == [
        by_name,
        by_nested_name,
    ]
    assert alerts_for_configured_source([by_adm2, by_record_location_id], JURISDICTION, "city") == [
        by_adm2,
        by_record_location_id,
    ]


def test_foreign_structured_location_name_or_id_is_excluded_not_accepted_as_untagged() -> None:
    foreign_nested_name = _warning(warning_id="alert-serial-111111")
    foreign_nested_name.pop("administrativeLevel")
    foreign_nested_name["location"] = {"name": "OtherDistrict"}

    foreign_nested_name_with_city = _warning(warning_id="alert-serial-222222")
    foreign_nested_name_with_city.pop("administrativeLevel")
    foreign_nested_name_with_city["location"] = {
        "name": "OtherDistrict",
        "adm2": JURISDICTION.city_name,
    }

    foreign_id_without_name = _warning(warning_id="alert-serial-333333")
    foreign_id_without_name.pop("administrativeLevel")
    foreign_id_without_name["location"] = {
        "id": "999999999",
        "cityId": JURISDICTION.city_id,
    }

    assert alerts_for_configured_source(
        [foreign_nested_name, foreign_nested_name_with_city, foreign_id_without_name],
        JURISDICTION,
        "district",
    ) == []
    assert alerts_for_configured_source(
        [foreign_nested_name, foreign_nested_name_with_city, foreign_id_without_name],
        JURISDICTION,
        "city",
    ) == []


def test_source_boundary_rejects_bare_or_conflicting_jurisdictions() -> None:
    bare_scope = _warning()
    bare_scope.pop("location")
    conflict = _warning(scope="city")
    conflict["location"] = _location("district")

    with pytest.raises(WarningContractError) as bare_exc:
        alerts_for_configured_source([bare_scope], JURISDICTION, "city")
    assert bare_exc.value.error_code == "missing_jurisdiction"

    with pytest.raises(WarningContractError) as conflict_exc:
        alerts_for_configured_source([conflict], JURISDICTION, "city")
    assert conflict_exc.value.error_code == "conflicting_jurisdiction"


def test_source_boundary_accepts_untagged_records_and_excludes_explicitly_foreign_ones() -> None:
    untagged = _warning()
    untagged.pop("administrativeLevel")
    untagged.pop("location")

    city_alerts = alerts_for_configured_source(
        [untagged, _warning(scope="other")],
        JURISDICTION,
        "city",
    )

    assert city_alerts == [untagged]
    with pytest.raises(WarningContractError) as exc_info:
        alerts_for_configured_source(
            [_warning(scope="district")],
            JURISDICTION,
            "city",
        )
    assert exc_info.value.error_code == "source_scope_mismatch"
