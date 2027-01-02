"""Report-bound, presentation-only telemetry packets for static charts."""
from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from datetime import datetime
from hashlib import sha256
from statistics import median
from typing import Any

from zont_analyzer.adapters.ydb.application import Database
from zont_analyzer.analytics.dhw import parse_opentherm_flags
from zont_analyzer.analytics.series_semantics import is_setpoint_series
from zont_analyzer.domain import Report

MAX_POINTS_PER_SERIES = 480
CHART_DATA_SCHEMA_VERSION = 2

_DERIVED_CACHE_CONTEXT_KEYS = frozenset({
    "gas",
    "gas_savings",
    "gas_interpretation_stale",
    "calculation_version",
    "control_settings_history",
    "control_settings_interpretation_stale",
    "regulation_facts",
    "regulation_comparisons",
    "regulation_interpretation_stale",
    "ai_facts_fingerprint",
    "seasonal_overview",
    "calendar_season_comparisons",
    "boiler_heating",
})

_ROLE_LABELS = {
    "control_temperature": "Контрольная температура",
    "target_temperature": "Цель помещения",
    "outdoor_temperature": "Наружная температура",
    "flow_temperature": "Подача",
    "target_flow_temperature": "Цель подачи (cs)",
    "return_temperature": "Обратка",
    "dhw_temperature": "Температура ГВС",
}

_CHART_ROLES = tuple(_ROLE_LABELS)


def build_chart_data(db: Database, report: Report) -> dict[str, Any] | None:
    """Return observed telemetry selected for this report, without changing it.

    The report's temporal-evidence identities are the original analytical
    selection.  Reusing them makes an archive rerender stable even if discovery
    later finds another sensor.  Older reports without these identities only
    get a series when its role is unambiguous.
    """
    from .season_overview import season_has_closed_days

    seasonal_daily = season_has_closed_days(report)
    rows = db.list_series()
    selected = _selected_rows(report, rows)
    series: dict[str, dict[str, Any]] = {}
    for role in _CHART_ROLES:
        if seasonal_daily and role in {"control_temperature", "target_temperature", "outdoor_temperature"}:
            continue
        row = selected.get(role)
        if row is None:
            continue
        points = _numeric_points(db, row, report)
        unit = str(row.get("unit") or "")
        if points:
            series[role] = {
                "label": _ROLE_LABELS[role],
                "unit": unit,
                "points": points,
            }
            if is_setpoint_series(str(row["source_type"]), str(row["metric_key"])):
                series[role]["interpolation"] = "step"
    bands = _state_bands(db, selected.get("boiler_state"), report)
    # New packets carry explicit gap markers.  The renderer must not infer
    # gaps again from setpoint cadence (setpoints are held state, not sensors).
    packet: dict[str, Any] = {"timezone": report.timezone, "gap_policy": "explicit", "series": series}
    if bands:
        packet["state_bands"] = bands
    return packet if series or bands else None


def cached_chart_data(db: Database, report: Report) -> dict[str, Any] | None:
    """Load or build a report-bound chart packet without changing canonical data.

    The cache deliberately follows the canonical report hash, rather than the
    mutable telemetry store.  Historical corrections therefore become visible
    after that report is recomputed; a retained archive keeps the observations
    it was first published with until then.
    """
    data = _load_chart_cache(db, report)
    if data is not None:
        return _complete_legacy_season_chart(db, report, data)
    data = build_chart_data(db, report)
    if data is not None:
        _store_chart_cache(db, report, data)
    return data


def _complete_legacy_season_chart(db: Database, report: Report, packet: dict[str, Any]) -> dict[str, Any]:
    if report.kind != "seasonal":
        return packet
    from .season_overview import season_has_closed_days

    series = packet.get("series")
    if season_has_closed_days(report) or not isinstance(series, dict) or "control_temperature" in series:
        return packet
    selected = _selected_rows(report, db.list_series()).get("control_temperature")
    if selected is None:
        return packet
    points = _numeric_points(db, selected, report)
    if len(points) < 2:
        return packet
    room = {"label": _ROLE_LABELS["control_temperature"], "unit": str(selected.get("unit") or ""),
            "points": points}
    augmented = {**packet, "series": {**series, "control_temperature": room}}
    _store_chart_cache(db, report, augmented)
    return augmented


def rebind_chart_cache(db: Database, original: Report, refreshed: Report) -> bool:
    """Reuse an original chart cache when only derived evidence changes.

    A refresh may change gas, settings or regulation facts while leaving the observed
    telemetry evidence untouched.  In that case the packet is still valid,
    so replace its validated cache entry with the refreshed report digest without
    consulting the telemetry database.
    """
    if _report_json_without_gas_context(original) != _report_json_without_gas_context(refreshed):
        return False

    try:
        target_key, target_digest = _cache_key(refreshed)
        if _decode_chart_cache(db.get_app_meta(target_key), target_digest) is not None:
            # Saved context refreshes carry the packet in their transaction.
            return True
        data = _load_chart_cache(db, original)
        if data is None:
            return False
        return _store_chart_cache(db, refreshed, data)
    except (OSError, ValueError, TypeError):
        return False


def _load_chart_cache(db: Database, report: Report) -> dict[str, Any] | None:
    key, digest = _cache_key(report)
    # Legacy entries remain readable until an explicitly reviewed cleanup. A
    # cache migration must never rebuild retained observations from telemetry.
    for candidate in (key, _legacy_cache_key(report)):
        try:
            data = _decode_chart_cache(db.get_app_meta(candidate), digest)
            if data is not None:
                if candidate != key:
                    _store_chart_cache(db, report, data)
                return data
        except (OSError, ValueError, TypeError):
            continue
    return None


def _store_chart_cache(db: Database, report: Report, data: dict[str, Any]) -> bool:
    key, digest = _cache_key(report)
    return db.set_report_chart_cache(report, key, _encode_chart_cache(digest, data))


def _decode_chart_cache(encoded: str | None, digest: str) -> dict[str, Any] | None:
    try:
        cached = json.loads(encoded or "null")
        if (
            isinstance(cached, Mapping)
            and cached.get("schema_version") == CHART_DATA_SCHEMA_VERSION
            and cached.get("report_digest") == digest
            and isinstance(cached.get("data"), Mapping)
        ):
            return dict(cached["data"])
    except (ValueError, TypeError):
        pass
    return None


def _encode_chart_cache(digest: str, data: dict[str, Any]) -> str:
    return json.dumps({
        "schema_version": CHART_DATA_SCHEMA_VERSION,
        "report_digest": digest,
        "data": data,
    }, ensure_ascii=False, separators=(",", ":"))


def _rebound_chart_cache_payload(original: Report, refreshed: Report, encoded: str | None) -> str | None:
    """Pure validation/encoding shared by transactional and pre-save refreshes."""
    if _report_json_without_gas_context(original) != _report_json_without_gas_context(refreshed):
        return None
    data = _decode_chart_cache(encoded, _cache_key(original)[1])
    return _encode_chart_cache(_cache_key(refreshed)[1], data) if data is not None else None


def _report_json_without_gas_context(report: Report) -> str:
    context = dict(report.context)
    for key in _DERIVED_CACHE_CONTEXT_KEYS:
        context.pop(key, None)
    return _canonical_report_json(report.model_copy(update={"context": context}))


def _canonical_report_json(report: Report) -> str:
    # Storage may reorder dictionary keys without changing any report facts.
    return json.dumps(report.model_dump(mode="json"), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"))


def _cache_key(report: Report) -> tuple[str, str]:
    digest = sha256(_canonical_report_json(report).encode("utf-8")).hexdigest()
    report_key = sha256(report.id.encode("utf-8")).hexdigest()
    return f"chart-data:v3:{report_key}", digest


def _legacy_cache_key(report: Report) -> str:
    key, digest = _cache_key(report)
    return f"chart-data:v2:{key.rsplit(':', 1)[1]}:{digest}"


def _selected_rows(report: Report, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    evidence = report.context.get("temporal_evidence")
    signals = evidence.get("signals") if isinstance(evidence, Mapping) else None
    by_identity = {_identity(row): row for row in rows}
    selected: dict[str, dict[str, Any]] = {}
    if isinstance(signals, Mapping):
        for details in signals.values():
            if not isinstance(details, Mapping):
                continue
            role, identity = details.get("role"), details.get("identity")
            if isinstance(role, str) and role in _CHART_ROLES and isinstance(identity, str):
                row = by_identity.get(identity)
                if row is not None:
                    selected[role] = row

    # Boiler state is selected by source semantics for CH/DHW state bands.
    boiler = [
        row for row in rows
        if row["source_type"] == "z3k_boiler_adapter" and row["metric_key"] == "s"
    ]
    if len(boiler) == 1:
        selected["boiler_state"] = boiler[0]

    for role in _CHART_ROLES:
        if role in selected:
            continue
        aliases = {role}
        if report.kind == "seasonal" and role == "control_temperature":
            aliases.add("control_indoor_temperature")
        candidates = [row for row in rows if row.get("role") in aliases]
        if len(candidates) == 1:
            selected[role] = candidates[0]
    return selected


def _identity(row: Mapping[str, Any]) -> str:
    return "/".join(str(row[key]) for key in ("device_id", "source_type", "entity_id", "metric_key"))


def _numeric_points(db: Database, row: Mapping[str, Any], report: Report) -> list[dict[str, Any]]:
    stateful = is_setpoint_series(str(row["source_type"]), str(row["metric_key"]))
    observations = db.fetch_numeric_observations(
        int(row["id"]), report.period_start, report.period_end, include_previous=stateful,
    )
    if stateful:
        # Setpoints carry through time, including the report's boundaries. An
        # explicit unknown ends the held segment at its actual timestamp.
        clipped = {max(timestamp, report.period_start): value for timestamp, value in observations}
        expanded: list[tuple[datetime, float | None]] = []
        current: float | None = None
        for timestamp, value in sorted(clipped.items()):
            if value is None and current is not None:
                expanded.append((timestamp, current))
            expanded.append((timestamp, value))
            current = value
        if current is not None:
            expanded.append((report.period_end, current))
        observations = expanded
    return _point_dicts(observations, stateful=stateful)


def _point_dicts(
    samples: Iterable[tuple[datetime, float | None]], *, stateful: bool = False,
) -> list[dict[str, Any]]:
    ordered: dict[datetime, tuple[float, bool]] = {}
    explicit_gap = False
    for timestamp, value in samples:
        if value is None or not math.isfinite(value):
            explicit_gap = True
            continue
        ordered[timestamp] = (float(value), explicit_gap)
        explicit_gap = False
    valid = [(timestamp, value) for timestamp, (value, _gap) in sorted(ordered.items())]
    marked = _mark_gaps(valid, stateful=stateful)
    explicit = {timestamp: gap for timestamp, (value, gap) in ordered.items()}
    marked = [
        (timestamp, value, gap_before or explicit.get(timestamp, False))
        for timestamp, value, gap_before in marked
    ]
    return [
        {"timestamp": timestamp.isoformat(), "value": value, **({"gap_before": True} if gap_before else {})}
        for timestamp, value, gap_before in _decimate(marked, preserve_changes=stateful)
    ]


def _mark_gaps(
    points: list[tuple[datetime, float]], *, stateful: bool = False,
) -> list[tuple[datetime, float, bool]]:
    if stateful:
        return [(timestamp, value, False) for timestamp, value in points]
    gaps = [
        (right[0] - left[0]).total_seconds()
        for left, right in zip(points, points[1:], strict=False)
        if right[0] > left[0]
    ]
    threshold = median(gaps) * 3 if gaps else math.inf
    return [
        (timestamp, value, bool(index and (timestamp - points[index - 1][0]).total_seconds() > threshold))
        for index, (timestamp, value) in enumerate(points)
    ]


def _decimate(
    points: list[tuple[datetime, float, bool]], limit: int = MAX_POINTS_PER_SERIES, *, preserve_changes: bool = False,
) -> list[tuple[datetime, float, bool]]:
    """Keep genuine extrema and boundaries, including every observed gap edge."""
    if len(points) <= limit:
        return points
    mandatory = {0, len(points) - 1}
    for index, point in enumerate(points):
        if point[2]:
            mandatory.update({candidate for candidate in (index - 1, index) if 0 <= candidate < len(points)})
        # A step series needs both sides of every commanded change so the
        # renderer can retain the horizontal and vertical edges after
        # decimation. This is harmless for measured series and preserves the
        # observed transition regardless of its value direction.
        if preserve_changes and index and point[1] != points[index - 1][1]:
            mandatory.update({index - 1, index})
    # The number of source gaps is normally small.  If it exceeds the visual
    # budget, retaining all edges is more truthful than silently joining them.
    if len(mandatory) >= limit:
        return [points[index] for index in sorted(mandatory)]
    bucket_count = max(1, (limit - len(mandatory)) // 2)
    bucket_width = len(points) / bucket_count
    selected = set(mandatory)
    for bucket in range(bucket_count):
        start, end = int(bucket * bucket_width), min(len(points), int((bucket + 1) * bucket_width))
        if start >= end:
            continue
        values = range(start, end)
        selected.add(min(values, key=lambda index: points[index][1]))
        selected.add(max(values, key=lambda index: points[index][1]))
    return [points[index] for index in sorted(selected)]


def _state_bands(
    db: Database, boiler_row: Mapping[str, Any] | None, report: Report,
) -> list[dict[str, str]]:
    """Use only contiguous observed OpenTherm state samples as thermal bands."""
    if boiler_row is None:
        return []
    samples = db.fetch_text_samples(int(boiler_row["id"]), report.period_start, report.period_end)
    if len(samples) < 2:
        return []
    gaps = [
        (right[0] - left[0]).total_seconds()
        for left, right in zip(samples, samples[1:], strict=False)
        if right[0] > left[0]
    ]
    allowed_gap = min(1800.0, max(60.0, median(gaps) * 3)) if gaps else 0.0
    bands: list[dict[str, str]] = []
    for (started_at, encoded), (ended_at, _next) in zip(samples, samples[1:], strict=False):
        if (ended_at - started_at).total_seconds() > allowed_gap:
            continue
        flags = parse_opentherm_flags(encoded)
        if "fl" not in flags:
            continue
        if "ch" in flags and "dhw" in flags:
            state, label = "concurrent", "Горелка: одновременный CH и ГВС"
        elif "ch" in flags:
            state, label = "ch", "Горелка: отопление (CH)"
        elif "dhw" in flags:
            state, label = "dhw", "Горелка: ГВС"
        else:
            continue
        band = {
            "started_at": max(started_at, report.period_start).isoformat(),
            "ended_at": min(ended_at, report.period_end).isoformat(),
            "state": state,
            "label": label,
        }
        if bands and bands[-1]["state"] == state and bands[-1]["ended_at"] == band["started_at"]:
            bands[-1]["ended_at"] = band["ended_at"]
        else:
            bands.append(band)
    return bands
