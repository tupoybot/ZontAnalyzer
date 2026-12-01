"""Presentation facts derived from completed daily reports, without telemetry reads."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from math import fsum, isfinite
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from zont_analyzer.analytics.burner_usage import burner_usage
from zont_analyzer.application.gas_aggregation import DailyGasAggregation, _purpose_split, expected_days
from zont_analyzer.application.gas_cost import scale_cost, sum_daily_gas_costs
from zont_analyzer.domain import Report
from zont_analyzer.domain.periods import Period, calendar_period

if TYPE_CHECKING:
    from zont_analyzer.adapters.ydb.application import Database

ALGORITHM_VERSION = "seasonal-overview-v2"
SEASONAL_GAS_VERSION = "gas-season-monthly-v1"
_ROLES = ("room", "target", "outdoor")
_FLAME_HOUR_FIELDS = ("flame_hours", "heating_flame_hours", "dhw_flame_hours", "purpose_unknown_flame_hours")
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


def _nonnegative(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number >= 0 else None


def _sum_field(rows: list[dict[str, Any]], field: str, *, complete: bool = False) -> float | None:
    values = [value for row in rows if (value := _nonnegative(row.get(field))) is not None]
    return fsum(values) if values and (not complete or len(values) == len(rows)) else None


def _validation(gas: dict[str, Any]) -> tuple[str, float, int] | None:
    model = _mapping(gas.get("model"))
    error = _nonnegative(model.get("validation_relative_error"))
    intervals = model.get("heldout_interval_count")
    version = gas.get("model_version")
    if (isinstance(version, str) and version and error is not None
            and isfinite(error * 100) and type(intervals) is int and intervals > 0):
        return version, error, intervals
    return None


def _bounds(gas: dict[str, Any], volume: float | None) -> tuple[float | None, float | None]:
    lower, upper = _nonnegative(gas.get("lower_m3")), _nonnegative(gas.get("upper_m3"))
    if volume is not None and lower is not None and upper is not None and lower <= volume <= upper:
        return lower, upper
    return None, None


def _monthly_gas_summary(gas: dict[str, Any], expected: int) -> dict[str, Any]:
    volume = _nonnegative(gas.get("volume_m3")) if gas.get("status") != "unknown" else None
    status = str(gas.get("status") or "estimated")
    included = _mapping(gas.get("aggregation")).get("available_days")
    if type(included) is not int:
        daily = gas.get("daily")
        included = (sum(_nonnegative(_mapping(day).get("volume_m3")) is not None for day in daily)
                    if isinstance(daily, list) else None)
    if type(included) is int:
        included = min(expected, max(0, included))
    elif _coverage(gas.get("coverage_pct")) == 100 and status != "partial" and volume is not None:
        included = expected
    else:
        included = 0 if volume is None else None
    scope = str(gas.get("scope") or "unknown")
    lower, upper = _bounds(gas, volume)
    validation = _validation(gas)
    if volume is None:
        included = 0
    return {
        "volume_m3": volume,
        "included_days": included,
        "expected_days": expected,
        "accuracy": {
            "measured_days": included if status == "measured" else 0,
            "estimated_days": included if status not in {"measured", "partial", "extrapolated"} else 0,
            "extrapolated_days": included if status == "extrapolated" else 0,
            "partial_days": included if status == "partial" else 0,
            "telemetry_coverage_pct": _coverage(gas.get("coverage_pct")),
            "uncertainty_pct": None,
            "lower_m3": lower,
            "upper_m3": upper,
            "model_validation": (
                [{"estimated_days": included, "relative_error_pct": round(validation[1] * 100, 4),
                  "heldout_interval_count": validation[2]}]
                if validation is not None and volume is not None and status != "measured" else []
            ),
            "mixed_scopes": scope == "mixed",
        },
        "scope_totals": [{"scope": scope, "days": included, "volume_m3": volume}] if volume is not None else [],
    }


def _covered_hours(rows: list[dict[str, Any]]) -> float | None:
    values: list[float] = []
    for row in rows:
        hours = _nonnegative(row.get("observed_hours"))
        coverage = _coverage(row["accuracy"].get("telemetry_coverage_pct"))
        if hours is not None:
            values.append(min(row["hours"], hours))
        elif coverage is not None:
            values.append(row["hours"] * coverage / 100)
    return fsum(values) if values else None


def _season_gas(
    rows: list[dict[str, Any]], period: Period, expected_days_count: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    period_hours = (period.observed_end.astimezone(UTC) - period.start.astimezone(UTC)).total_seconds() / 3600
    known = [row for row in rows if row["volume_m3"] is not None]
    volume = _sum_field(known, "volume_m3")
    complete = bool(known) and len(known) == len(rows) and all(
        row["status"] != "partial" for row in known
    )
    status = "unknown"
    if known:
        statuses = {row["status"] for row in known}
        status = ("partial" if not complete else "measured" if statuses == {"measured"} else
                  "extrapolated" if "extrapolated" in statuses else "estimated")
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in known:
        for scope in row["scope_totals"]:
            grouped[scope["scope"]].append(scope)
    scope_totals = [
        {"scope": key,
         "days": int(days) if (days := _sum_field(items, "days", complete=True)) is not None else None,
         "volume_m3": _sum_field(items, "volume_m3")}
        for key, items in sorted(grouped.items())
    ]
    scope = next(iter(grouped)) if len(grouped) == 1 else "mixed" if grouped else "unknown"
    days = _sum_field(rows, "included_days", complete=True)
    observed = _covered_hours(rows)
    coverage = observed / period_hours * 100 if observed is not None and period_hours else None
    cost = sum_daily_gas_costs(known, period_hours=period_hours, timezone=period.timezone,
                               limitation="incomplete_gas_months")
    cost["basis"] = "saved_monthly_cards"
    cost["limitations"] = [
        code.replace("saved_daily_cost_", "saved_month_cost_") for code in cost["limitations"]
    ]
    accuracy_rows = [row["accuracy"] for row in known]
    lower = _sum_field(accuracy_rows, "lower_m3", complete=True)
    upper = _sum_field(accuracy_rows, "upper_m3", complete=True)
    accuracy: dict[str, Any] = {
        field: int(count) if (count := _sum_field(accuracy_rows, field, complete=True)) is not None
        else (0 if not accuracy_rows else None)
        for field in ("measured_days", "estimated_days", "extrapolated_days", "partial_days")
    }
    accuracy.update(
        telemetry_coverage_pct=round(coverage, 2) if coverage is not None else None,
        uncertainty_pct=None, lower_m3=lower, upper_m3=upper, mixed_scopes=scope == "mixed",
        model_validation=[item for row in accuracy_rows for item in row["model_validation"]],
    )
    summary = {
        "volume_m3": volume, "cost": cost, "included_days": int(days) if days is not None else None,
        "expected_days": expected_days_count, "accuracy": accuracy, "scope_totals": scope_totals,
    }
    gas: dict[str, Any] = {
        "algorithm_version": SEASONAL_GAS_VERSION, "epistemic_level": "derived",
        "scope": scope, "status": status, "volume_m3": volume, "cost": cost,
        "lower_m3": lower, "upper_m3": upper, "observed_days": summary["included_days"],
        "observed_hours": observed, "coverage_pct": coverage, "complete": period.complete,
        "average_daily_m3": volume / expected_days_count if complete and expected_days_count
        and volume is not None else None,
        "source": "Сохранённые месячные отчёты и завершённые дни на неполных краях сезона.",
        "uncertainty_method": "Сумма сохранённых границ за включённые интервалы.",
        "reasons": [], "ai_stale": False,
        "aggregation": {
            "expected_days": expected_days_count, "available_days": summary["included_days"],
            "complete_volume": complete, "month_sources": [row["source"] for row in rows],
        },
        **{field: _sum_field(rows, field) for field in _FLAME_HOUR_FIELDS},
    }
    gas.update(burner_usage(gas, period_hours))
    if complete and expected_days_count:
        gas["average_daily_cost"] = scale_cost(cost, 1 / expected_days_count, basis="average_daily_from_period_cost")
        gas["average_weekly_cost"] = scale_cost(cost, 7 / expected_days_count, basis="average_weekly_from_period_cost")
        gas["average_weekly_m3"] = (gas["average_daily_m3"] or 0) * 7
    split = _purpose_split(rows, period_hours=period_hours, timezone=period.timezone)
    if split is not None:
        purpose_days = _sum_field(
            [row for row in rows if _mapping(row.get("purpose_split")).get("status") in {"estimated", "partial"}],
            "included_days", complete=True,
        )
        split.update(included_days=int(purpose_days) if purpose_days is not None else None,
                     expected_days=expected_days_count)
        gas["purpose_split"] = split
    return gas, summary



class SeasonalOverview:
    def __init__(self, period: Period) -> None:
        self.period = period
        self._expected = {start: (day.isoformat(), end) for day, start, end in expected_days(period)}
        self._temperatures: dict[str, dict[str, _Temperature]] = {}
        self._gas_validation: dict[str, tuple[str, float, int]] = {}
        zone = ZoneInfo(period.timezone)
        start = period.start.astimezone(UTC)
        end = period.observed_end.astimezone(UTC)
        cursor = start.astimezone(zone).date()
        self._months: list[tuple[str, datetime, datetime, DailyGasAggregation | None]] = []
        while True:
            bounds = calendar_period("monthly", cursor, period.timezone)
            left, right = max(start, bounds.start), min(end, bounds.end)
            edge = None
            if (left, right) != (bounds.start, bounds.end):
                edge = DailyGasAggregation(Period(
                    kind="monthly", start=left, end=right, observed_end=right, complete=True, timezone=period.timezone,
                ))
            self._months.append((cursor.isoformat()[:7], left, right, edge))
            if bounds.end >= end:
                break
            cursor = bounds.end.astimezone(zone).date()
        self._edges = {month: edge for month, _start, _end, edge in self._months if edge is not None}

    def include(self, report: Report) -> None:
        expected = self._expected.get(report.period_start)
        if report.kind != "daily" or expected is None:
            return
        day, end = expected
        if report.period_end == end and report.generated_at >= end and day not in self._temperatures:
            self._temperatures[day] = _temperatures(report)
            edge = self._edges.get(day[:7])
            if edge is not None:
                edge.include(report)
                validation = _validation(_mapping(report.context.get("gas")))
                if validation is not None:
                    self._gas_validation[day] = validation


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

        return row

    def build(self, db: Database) -> dict[str, Any]:
        days_by_month: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for start, (day, end) in self._expected.items():
            days_by_month[day[:7]].append((day, (end - start).total_seconds()))
        months: list[dict[str, Any]] = []
        gas_rows: list[dict[str, Any]] = []
        savings: dict[str, Any] = {
            "status": "unknown", "comparisons": [],
            "reason": "В сохранённых отчётах за сезон нет оценки экономии.",
        }
        for month, start, end, edge in self._months:
            days = days_by_month[month]
            row = self._month(start, end, days)
            hours = (end - start).total_seconds() / 3600
            saved: dict[str, Any] = {}
            report_id = None
            source = "missing_monthly_report"
            if edge is not None:
                source = "daily_edge"
                saved, edge_savings = edge.contexts()
                if edge_savings.get("source_report_id"):
                    savings = edge_savings
                by_day = {
                    day["day"]: {**day, "validation": self._gas_validation.get(day["day"])} for day in saved["daily"]
                }
                gas = _selected_gas_total(days, by_day)
                if saved["volume_m3"] is None and gas["volume_m3"] is not None:
                    # An edge can contain several day scopes. Each selected day
                    # contributes once, including its own already saved price.
                    saved["cost"] = sum_daily_gas_costs(
                        saved["daily"], period_hours=hours, timezone=self.period.timezone,
                    )
                heating_days = sum(
                    value.get("heating_flame_hours") is not None and bool(_coverage(value.get("coverage_pct")))
                    for value in by_day.values()
                )
            else:
                report = db.report(f"report:monthly:{int(start.timestamp())}:report-v2")
                if (report is not None and report.kind == "monthly" and report.period_start == start
                        and report.period_end == end and report.generated_at >= end):
                    source, report_id = "monthly_report", report.id
                    saved = _mapping(report.context.get("gas"))
                    report_savings = _mapping(report.context.get("gas_savings"))
                    if report_savings:
                        savings = {**report_savings, "source_report_id": report.id}
                gas = _monthly_gas_summary(saved, len(days))
                # Legacy monthly facts delimit burner hours, without a count
                # of valid days for heating specifically.
                heating_days = None
            cost = saved.get("cost") if gas["volume_m3"] is not None else None
            if isinstance(cost, dict) and "amounts" not in cost and "amount" in cost and "currency" in cost:
                cost = {**cost, "amounts": [{"amount": cost["amount"], "currency": cost["currency"]}]}
            row.update(
                month=month, gas_source=source, gas_source_report_id=report_id,
                gas_volume_m3=gas["volume_m3"], gas_cost=cost, gas_included_days=gas["included_days"],
                gas_accuracy=gas["accuracy"], gas_totals=gas["scope_totals"],
                heating_days=heating_days, heating_flame_hours=_nonnegative(saved.get("heating_flame_hours")),
            )
            months.append(row)
            gas_rows.append({
                **gas, "cost": cost, "start": start.isoformat(), "end": end.isoformat(),
                "hours": hours, "source": source, "observed_hours": saved.get("observed_hours"),
                "status": saved.get("status", "estimated"), "purpose_split": saved.get("purpose_split"),
                **{field: saved.get(field) for field in _FLAME_HOUR_FIELDS},
            })
        gas, summary = _season_gas(gas_rows, self.period, len(self._expected))
        overview = {
            "algorithm_version": ALGORITHM_VERSION, "timezone": self.period.timezone,
            "expected_days": len(self._expected), "included_days": len(self._temperatures),
            "days": self._days(), "months": months, "gas_selected_total": summary,
        }
        return {"seasonal_overview": overview, "gas": gas, "gas_savings": savings}


def build_seasonal_report_context(db: Database, period: Period) -> dict[str, Any]:
    """Build the presentation and gas facts without reading raw telemetry."""
    overview = SeasonalOverview(period)
    for daily in db.daily_reports(period.start, period.observed_end, timezone=period.timezone):
        overview.include(daily)
    return overview.build(db)


def build_seasonal_overview(db: Database, period: Period) -> dict[str, Any]:
    return _mapping(build_seasonal_report_context(db, period)["seasonal_overview"])


def seasonal_month_gas_facts(gas: dict[str, Any]) -> tuple[Any, ...]:
    """Identify changes to monthly gas facts consumed by seasonal reports."""
    cost = _mapping(gas.get("cost"))
    split = _mapping(gas.get("purpose_split"))
    components = _mapping(split.get("components"))
    return (
        gas.get("volume_m3"), cost.get("amounts", cost.get("amount")), cost.get("status"), cost.get("coverage_pct"),
        cost.get("currency"), gas.get("scope"), gas.get("status"), gas.get("coverage_pct"),
        _mapping(gas.get("aggregation")).get("available_days"), _validation(gas),
        tuple(gas.get(field) for field in _FLAME_HOUR_FIELDS),
        gas.get("lower_m3"), gas.get("upper_m3"), split.get("scope"), split.get("status"),
        split.get("unallocated_m3"), _mapping(split.get("unallocated_cost")).get("amounts"),
        [(name, _mapping(component).get("volume_m3"), _mapping(_mapping(component).get("cost")).get("amounts"))
         for name, component in sorted(components.items())],
    )


def ensure_seasonal_overview(db: Database, report: Report, *, force: bool = False) -> Report:
    """Refresh saved seasonal presentation and gas while preserving its historical AI."""
    saved = _mapping(report.context.get("seasonal_overview"))
    if report.kind != "seasonal" or (not force and saved.get("algorithm_version") == ALGORITHM_VERSION):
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
    try:
        saved_calendar = Period.model_validate(saved_period)
    except ValidationError:
        pass
    else:
        if (saved_calendar.kind == "seasonal" and saved_calendar.timezone == report.timezone
                and saved_calendar.start == report.period_start
                and report.period_end in {saved_calendar.end, saved_calendar.observed_end}):
            period = saved_calendar
    new_facts = build_seasonal_report_context(db, period)
    context = {**report.context, **new_facts}
    old_gas = _mapping(report.context.get("gas"))
    gas = new_facts["gas"]

    def monthly_values(overview: dict[str, Any]) -> list[tuple[Any, ...]]:
        return [
            (row["month"], row.get("gas_source"), row.get("gas_volume_m3"),
             _mapping(row.get("gas_cost")).get("amounts"), _mapping(row.get("gas_cost")).get("status"),
             row.get("gas_included_days"), row.get("gas_accuracy"))
            for row in overview.get("months", [])
        ]

    previous_visible = _mapping(_mapping(old_gas.get("aggregation")).get("selected_total"))
    facts_changed = (seasonal_month_gas_facts(old_gas) != seasonal_month_gas_facts(gas)
                     or (previous_visible and previous_visible.get("volume_m3") != gas.get("volume_m3"))
                     or monthly_values(saved) != monthly_values(new_facts["seasonal_overview"]))
    if report.ai_used and (facts_changed or old_gas.get("ai_stale") or context.get("gas_interpretation_stale")):
        gas["ai_stale"] = True
        context["gas_interpretation_stale"] = True
    if context == report.context:
        return report
    refreshed = report.model_copy(update={"context": context})
    if not db.reports.replace_context(report, refreshed):
        raise RuntimeError("report changed during seasonal overview refresh; retry publication")
    return refreshed
