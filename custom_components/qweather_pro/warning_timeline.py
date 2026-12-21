"""Persistent 24-hour regional warning state-transition timeline."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any

from .const import DOMAIN

WARNING_TIMELINE_STORE_VERSION = 1
_RETENTION = timedelta(hours=24)
_LEVEL_RANK: dict[str, int] = {"blue": 1, "yellow": 2, "orange": 3, "red": 4}
_SOURCE_LEVELS: tuple[str, ...] = ("city", "district")


def warning_timeline_store_key(subentry_id: str) -> str:
    """Return the Home Assistant Store key for one location's warning timeline."""
    return f"{DOMAIN}_warning_timeline_{subentry_id}"


def _parse_aware_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _source_snapshot(contract: Mapping[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """Index source warnings by source level and stable hazard identity."""
    snapshot: dict[str, dict[str, dict[str, Any]]] = {}
    sources = contract.get("sources")
    if not isinstance(sources, Mapping):
        return snapshot
    for source_level in _SOURCE_LEVELS:
        source = sources.get(source_level)
        warnings = source.get("warnings") if isinstance(source, Mapping) else None
        if not isinstance(warnings, list):
            continue
        for warning in warnings:
            if isinstance(warning, Mapping) and isinstance(
                hazard_id := warning.get("hazard_id"), str
            ):
                snapshot.setdefault(source_level, {})[hazard_id] = deepcopy(dict(warning))
    return snapshot


def _event_action(
    previous: Mapping[str, Any] | None, current: Mapping[str, Any] | None
) -> str:
    """Classify one normalized source transition without inspecting titles."""
    if previous is None:
        return "issued"
    if current is None:
        return "cleared"
    previous_level = previous.get("level")
    current_level = current.get("level")
    if (
        isinstance(previous_level, str)
        and isinstance(current_level, str)
        and previous_level != current_level
        and previous_level in _LEVEL_RANK
        and current_level in _LEVEL_RANK
    ):
        return (
            "upgraded"
            if _LEVEL_RANK[current_level] > _LEVEL_RANK[previous_level]
            else "downgraded"
        )
    return "updated"


def _event_sort_key(event: Mapping[str, Any]) -> float:
    ts = _parse_aware_timestamp(event.get("occurred_at"))
    if ts is None:
        return float("-inf")
    return ts.astimezone(timezone.utc).timestamp()


class WarningTimeline:
    """Track source-level warning transitions and retain only the last 24 hours."""

    def __init__(
        self,
        jurisdiction_key: str,
        *,
        events: list[dict[str, Any]] | None = None,
        source_snapshot: dict[str, dict[str, dict[str, Any]]] | None = None,
    ) -> None:
        self.jurisdiction_key = jurisdiction_key
        self._events = events or []
        self._source_snapshot = source_snapshot or {}

    @classmethod
    def from_storage(
        cls, payload: object, jurisdiction_key: str, now: datetime
    ) -> WarningTimeline:
        """Restore a matching timeline or reset it when jurisdiction changes."""
        if not isinstance(payload, Mapping) or payload.get("jurisdiction") != jurisdiction_key:
            return cls(jurisdiction_key)
        events = payload.get("events")
        source_snapshot = payload.get("source_snapshot")
        timeline = cls(
            jurisdiction_key,
            events=[deepcopy(dict(event)) for event in events if isinstance(event, Mapping)]
            if isinstance(events, list)
            else [],
            source_snapshot=deepcopy(source_snapshot)
            if isinstance(source_snapshot, dict)
            else {},
        )
        timeline.prune(now)
        return timeline

    @property
    def events(self) -> list[dict[str, Any]]:
        """Return newest-first JSON-safe timeline events."""
        return sorted(
            (deepcopy(event) for event in self._events),
            key=_event_sort_key,
            reverse=True,
        )

    def observe(self, contract: Mapping[str, Any], now: datetime) -> bool:
        """Record all source-level changes from one newly built warning contract."""
        current_snapshot = _source_snapshot(contract)
        changed = False
        for source_level in _SOURCE_LEVELS:
            previous = self._source_snapshot.get(source_level, {})
            current = current_snapshot.get(source_level, {})
            for hazard_id in sorted(previous.keys() | current.keys()):
                before = previous.get(hazard_id)
                after = current.get(hazard_id)
                if before == after:
                    continue
                changed = True
                warning = after or before
                if warning is None:
                    continue
                action = _event_action(before, after)
                event: dict[str, Any] = {
                    "hazard_id": hazard_id,
                    "hazard_name": warning.get("hazard_name"),
                    "source_level": source_level,
                    "action": action,
                    "level": warning.get("level"),
                    "occurred_at": now.isoformat(),
                    "warning": deepcopy(warning),
                }
                if action in ("upgraded", "downgraded") and before is not None:
                    event["previous_level"] = before.get("level")
                    event["previous_sender"] = before.get("sender")
                self._events.append(event)
        self._source_snapshot = current_snapshot
        return self.prune(now) or changed

    def prune(self, now: datetime) -> bool:
        """Drop events outside the rolling 24-hour retention window."""
        cutoff = now - _RETENTION
        retained: list[dict[str, Any]] = []
        changed = False
        for event in self._events:
            timestamp = _parse_aware_timestamp(event.get("occurred_at"))
            if timestamp is None or timestamp < cutoff:
                changed = True
                continue
            retained.append(event)
        if changed:
            self._events = retained
        return changed

    def as_storage(self) -> dict[str, Any]:
        """Serialize timeline state for HA Store persistence."""
        return {
            "jurisdiction": self.jurisdiction_key,
            "events": deepcopy(self._events),
            "source_snapshot": deepcopy(self._source_snapshot),
        }
