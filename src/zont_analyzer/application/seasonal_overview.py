"""Presentation facts derived from completed daily reports, without telemetry reads."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from math import fsum, isfinite
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from zont_analyzer.application.gas_aggregation import DailyGasAggregation, expected_days
from zont_analyzer.domain import Report
from zont_analyzer.domain.periods import Period, calendar_period

if TYPE_CHECKING:
    from zont_analyzer.adapters.ydb.application import Database

ALGORITHM_VERSION = "seasonal-overview-v1"
_ROLES = ("room", "target", "outdoor")
_GAS_SCOPES = frozenset({"boiler", "shared_meter", "whole_meter", "mixed"})


@dataclass(frozen=True)
class _Temperature:
    value: float | None = None
    coverage: float | None = None
    source: str | None = None


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def _coverage(value: Any) -> float | None:
    numeric = _number(value)
    return numeric if numeric is not None and 0 <= numeric <= 100 else None


def _temperatures(report: Report) -> dict[str, _Temperature]:
    temporal = _mapping(report.context.get("temporal_evidence"))
    quality = _mapping(temporal.get("quality"))
    signals = _mapping(temporal.get("signals"))
    metrics = {item.name: item.value for item in report.metrics}
    room_sensor = _mapping(_mapping(report.context.get("sensors")).get("control_temperature"))
    result: dict[str, _Temperature] = {}
    for role, signal, legacy in (
        ("room", "control_temperature", "mean_temperature_c"),
        ("target", "target_temperature", None),
        ("outdoor", "outdoor_temperature", "outdoor_mean_temperature_c"),
    ):
        statistic = _mapping(quality.get(signal))
        value = _number(statistic.get("mean"))
        coverage = _coverage(statistic.get("coverage_pct"))
        if role == "target" and "period_target_mean_c" in report.context:
            value = _number(report.context.get("period_target_mean_c"))
            coverage = _coverage(report.context.get("period_target_coverage_pct"))
        elif value is None and legacy is not None and "mean" not in statistic:
            value = _number(metrics.get(legacy))
            if role == "room" and coverage is None:
                coverage = report.quality.coverage_pct
        if coverage == 0 or (coverage is None and (role == "target" or "mean" in statistic)):
            value = None

        identity = _mapping(signals.get(signal)).get("identity")
        # Older room reports may have the selected sensor outside temporal
        # evidence. Prefer this identity consistently whenever it is present.
        if role == "room" and all(room_sensor.get(key) for key in ("source_type", "entity_id", "metric_key")):
            identity = "/".join(str(room_sensor[key]) for key in ("source_type", "entity_id", "metric_key"))
        result[role] = _Temperature(value, coverage, identity if isinstance(identity, str) and identity else None)
    return result


def _selected_gas_total(
    days: list[tuple[str, float]], gas_by_day: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    scopes: dict[str, list[float]] = defaultdict(list)
    statuses: Counter[str] = Counter()
    covered_seconds: list[float] = []
    bounds: list[tuple[float, float]] = []
    validation_days: Counter[tuple[str, float, int]] = Counter()
    for day, duration in days:
        gas = gas_by_day.get(day, {})
        volume = _number(gas.get("volume_m3"))
        if volume is None or volume < 0:
            continue
        scope = gas.get("scope")
        known_scope = scope if isinstance(scope, str) and scope in _GAS_SCOPES else "unknown"
        scopes[known_scope].append(volume)
        statuses[str(gas.get("status") or "estimated")] += 1
        validation = gas.get("validation")
        if validation is not None and gas.get("status") != "measured":
            validation_days[validation] += 1
        observed_hours = _number(gas.get("observed_hours"))
        coverage = _coverage(gas.get("coverage_pct"))
        if observed_hours is not None and observed_hours >= 0:
            covered_seconds.append(min(duration, 3600 * observed_hours))
        elif coverage is not None:
            covered_seconds.append(duration * coverage / 100)
        lower = _number(gas.get("lower_m3"))
        upper = _number(gas.get("upper_m3"))
        if lower is not None and upper is not None and 0 <= lower <= volume <= upper:
            bounds.append((lower, upper))

    included = statuses.total()
    expected_seconds = fsum(duration for _, duration in days)
    complete_bounds = len(bounds) == included and included > 0
    # Each day contributes only its selected saved value. A modelled
    # allocation for a day with a meter measurement is a separate estimate.
    return {
        "volume_m3": fsum(volume for values in scopes.values() for volume in values) if included else None,
        "included_days": included,
        "expected_days": len(days),
        "accuracy": {
            "measured_days": statuses["measured"],
            "estimated_days": included - statuses["measured"] - statuses["extrapolated"] - statuses["partial"],
            "extrapolated_days": statuses["extrapolated"],
            "partial_days": statuses["partial"],
            "telemetry_coverage_pct": (
                round(100 * fsum(covered_seconds) / expected_seconds, 2)
                if expected_seconds and covered_seconds else None
            ),
            "uncertainty_pct": None,
            "lower_m3": fsum(lower for lower, _ in bounds) if complete_bounds else None,
            "upper_m3": fsum(upper for _, upper in bounds) if complete_bounds else None,
            "model_validation": [
                {"estimated_days": count, "relative_error_pct": round(error * 100, 4),
                 "heldout_interval_count": intervals}
                for (_version, error, intervals), count in sorted(validation_days.items())
            ],
            "mixed_scopes": len(scopes) > 1 or "mixed" in scopes,
        },
        "scope_totals": [
            {"scope": scope, "days": len(values), "volume_m3": fsum(values)}
            for scope, values in sorted(scopes.items())
        ],
    }


class SeasonalOverview:
    def __init__(self, period: Period) -> None:
        self.period = period
        self._expected = {start: (day.isoformat(), end) for day, start, end in expected_days(period)}
        self._temperatures: dict[str, dict[str, _Temperature]] = {}
        self._gas_validation: dict[str, tuple[str, float, int]] = {}

    def include(self, report: Report) -> None:
        expected = self._expected.get(report.period_start)
        if report.kind != "daily" or expected is None:
            return
        day, end = expected
        if report.period_end == end and report.generated_at >= end and day not in self._temperatures:
            self._temperatures[day] = _temperatures(report)
            gas = _mapping(report.context.get("gas"))
            model = _mapping(gas.get("model"))
            error = _number(model.get("validation_relative_error"))
            intervals = model.get("heldout_interval_count")
            version = gas.get("model_version")
            if (isinstance(version, str) and version and error is not None and error >= 0
                    and isfinite(error * 100) and type(intervals) is int and intervals > 0):
                self._gas_validation[day] = (version, error, intervals)

    def _days(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        sources: dict[str, str | None] = {role: None for role in _ROLES}
        segments = {role: 0 for role in _ROLES}
        for day, _end in self._expected.values():
            saved = self._temperatures.get(day)
            row: dict[str, Any] = {"day": day, "included": saved is not None}
            for role in _ROLES:
                value = saved[role] if saved is not None else _Temperature()
                row[f"{role}_c"] = value.value
                row[f"{role}_coverage_pct"] = value.coverage
                if value.value is None:
                    row[f"{role}_segment"] = None
                    continue
                if value.source != sources[role]:
                    segments[role] += 1
                    sources[role] = value.source
                row[f"{role}_segment"] = segments[role]
            rows.append(row)
        return rows

    def _month(
        self, start: datetime, end: datetime, days: list[tuple[str, float]],
        gas_by_day: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "start": start.isoformat(), "end": end.isoformat(), "expected_days": len(days),
            "included_days": sum(day in self._temperatures for day, _duration in days),
        }
        duration = fsum(seconds for _day, seconds in days)
        for role in _ROLES:
            values = [(self._temperatures[day][role], seconds) for day, seconds in days if day in self._temperatures]
            weighted = [
                (value, seconds * value.coverage / 100)
                for value, seconds in values
                if value.value is not None and value.coverage is not None and value.coverage > 0
            ]
            covered = fsum(seconds for _, seconds in weighted)
            mixed_sources = len({value.source for value, _weight in weighted}) > 1
            row[f"{role}_c"] = (
                round(fsum((value.value or 0) * seconds for value, seconds in weighted) / covered, 4)
                if covered and not mixed_sources else None
            )
            row[f"{role}_coverage_pct"] = round(100 * covered / duration, 2) if duration else 0.0
            row[f"{role}_days"] = len(weighted)
            row[f"{role}_mixed_sources"] = mixed_sources

        heating_hours: list[float] = []
        for day, day_duration in days:
            gas = gas_by_day.get(day, {})
            hours = _number(gas.get("heating_flame_hours"))
            coverage = _coverage(gas.get("coverage_pct"))
            if hours is not None and 0 <= hours <= day_duration / 3600 and coverage:
                heating_hours.append(hours)
        row["heating_days"] = len(heating_hours)
        row["heating_flame_hours"] = round(fsum(heating_hours), 4) if heating_hours else None
        gas_total = _selected_gas_total(days, gas_by_day)
        row["gas_volume_m3"] = gas_total["volume_m3"]
        row["gas_included_days"] = gas_total["included_days"]
        row["gas_accuracy"] = gas_total["accuracy"]
        row["gas_totals"] = gas_total["scope_totals"]
        return row

    def build(self, gas: dict[str, Any]) -> dict[str, Any]:
        days_by_month: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for start, (day, end) in self._expected.items():
            days_by_month[day[:7]].append((day, (end - start).total_seconds()))
        gas_by_day = {row["day"]: {**row, "validation": self._gas_validation.get(row["day"])} for row in gas["daily"]}
        zone = ZoneInfo(self.period.timezone)
        start = self.period.start.astimezone(UTC)
        observed_end = self.period.observed_end.astimezone(UTC)
        cursor = start.astimezone(zone).date()
        months: list[dict[str, Any]] = []
        while True:
            period = calendar_period("monthly", cursor, self.period.timezone)
            month = cursor.isoformat()[:7]
            row = self._month(max(start, period.start), min(observed_end, period.end),
                              days_by_month[month], gas_by_day)
            months.append({"month": month, **row})
            if period.end >= observed_end:
                break
            cursor = period.end.astimezone(zone).date()
        return {
            "algorithm_version": ALGORITHM_VERSION, "timezone": self.period.timezone,
            "expected_days": len(self._expected), "included_days": len(self._temperatures),
            "days": self._days(), "months": months,
            "gas_selected_total": _selected_gas_total(
                [day for month_days in days_by_month.values() for day in month_days], gas_by_day,
            ),
        }


def build_seasonal_overview(db: Database, period: Period) -> dict[str, Any]:
    """Enrich an existing published report without regenerating its facts or AI."""
    overview = SeasonalOverview(period)
    gas = DailyGasAggregation(period)
    for daily in db.daily_reports(period.start, period.observed_end, timezone=period.timezone):
        overview.include(daily)
        gas.include(daily)
    context, _savings = gas.contexts()
    return overview.build(context)


def ensure_seasonal_overview(db: Database, report: Report) -> Report:
    """CAS-save the presentation view once, retaining canonical facts and AI."""
    saved = _mapping(report.context.get("seasonal_overview"))
    if report.kind != "seasonal" or saved.get("algorithm_version") == ALGORITHM_VERSION:
        return report

    observed_end = report.period_end
    saved_period = _mapping(report.context.get("period"))
    raw_observed_end = saved_period.get("observed_end")
    if isinstance(raw_observed_end, str):
        try:
            candidate = datetime.fromisoformat(raw_observed_end.replace("Z", "+00:00"))
            if candidate.tzinfo is not None and report.period_start < candidate <= report.period_end:
                observed_end = candidate
        except ValueError:
            pass
    period = Period(
        kind="seasonal", start=report.period_start, end=report.period_end,
        observed_end=observed_end, timezone=report.timezone,
        complete=observed_end == report.period_end,
    )
    refreshed = report.model_copy(update={
        "context": {
            **report.context,
            "seasonal_overview": build_seasonal_overview(db, period),
        },
    })
    if not db.reports.replace_context(report, refreshed):
        raise RuntimeError("report changed during seasonal overview refresh; retry publication")
    return refreshed
