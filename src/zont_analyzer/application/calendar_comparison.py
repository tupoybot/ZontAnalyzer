"""Weather-matched calendar season comparisons from saved daily reports."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from zont_analyzer.analytics.evidence import EvidenceMetric
from zont_analyzer.application.period_comparison import ComparisonWindow, compare_periods
from zont_analyzer.domain import Report
from zont_analyzer.domain.periods import Period

MIN_COVERAGE = 70
MAX_WEATHER_DELTA_C = 2
MAX_PAIRS = 3
WEATHER = "outdoor_mean_temperature_c"
ROOM = "calendar_room_temperature_c"
REQUEST = "heating_request_time_pct"


@dataclass(frozen=True)
class CalendarDay:
    window: ComparisonWindow
    outdoor: float | None
    outdoor_source: str | None
    room_source: str | None
    request_scope: str | None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) else None


def _temperature(evidence: dict[str, Any], role: str) -> tuple[float | None, float, str | None]:
    stat = evidence.get("quality", {}).get(role, {})
    coverage = _number(stat.get("coverage_pct")) or 0
    source = evidence.get("signals", {}).get(role, {}).get("identity")
    return (
        _number(stat.get("mean")) if MIN_COVERAGE <= coverage <= 100 else None,
        max(0, min(100, coverage)),
        source if isinstance(source, str) and source else None,
    )


def request_observation(report: Report) -> tuple[float, float, str] | None:
    """Return active and observed seconds for one identifiable heating circuit."""
    evidence = report.context.get("temporal_evidence", {})
    circuits = report.context.get("regulation_facts", {}).get("circuits", [])
    target = evidence.get("signals", {}).get("target_temperature", {}).get("identity")
    if isinstance(target, str) and len(parts := target.split("/", 3)) == 4:
        circuits = [
            circuit for circuit in circuits
            if str(circuit.get("device_id")) == parts[0]
            and str(circuit.get("circuit_id")) == parts[2].rsplit(":", 1)[-1]
        ]
    if len(circuits) != 1:
        return None
    circuit = circuits[0]
    scope = circuit.get("scope")
    if not isinstance(scope, str) or not scope:
        return None
    try:
        start = datetime.fromisoformat(circuit["period_start"])
        end = datetime.fromisoformat(circuit["period_end"])
    except (KeyError, TypeError, ValueError):
        return None
    if (start, end) != (report.period_start, report.period_end):
        return None
    metric = circuit.get("metrics", {}).get("observed_request_active_seconds", {})
    active, observed = _number(metric.get("value")), _number(metric.get("denominator"))
    duration = (end - start).total_seconds()
    if (metric.get("denominator_unit") != "seconds" or active is None or observed is None
            or not 0 <= active <= observed + 1e-6 or not 0 < observed <= duration + 1e-6):
        return None
    observed = min(observed, duration)
    return min(active, observed), observed, scope


def calendar_day(report: Report, window: ComparisonWindow) -> CalendarDay:
    evidence = report.context.get("temporal_evidence", {})
    outdoor, outdoor_coverage, outdoor_source = _temperature(evidence, "outdoor_temperature")
    room, room_coverage, room_source = _temperature(evidence, "control_temperature")
    observed_request = request_observation(report)
    request, request_coverage, request_seconds, request_scope = None, 0.0, None, None
    if observed_request is not None:
        active, request_seconds, request_scope = observed_request
        duration = (report.period_end - report.period_start).total_seconds()
        request_coverage = request_seconds / duration * 100
        request = active / request_seconds * 100 if request_coverage >= MIN_COVERAGE else None
    metrics = [
        EvidenceMetric(
            id=f"calendar-comparison:{report.id}:{name}", name=name, value=value,
            unit=unit, source="derived", coverage_pct=coverage, denominator=denominator,
            denominator_unit="seconds" if denominator is not None else None,
            unavailable_reason="calendar_insufficient_observations" if value is None else None,
        )
        for name, value, unit, coverage, denominator in (
            (WEATHER, outdoor, "celsius", outdoor_coverage, None),
            (ROOM, room, "celsius", room_coverage, None),
            (REQUEST, request, "percent", request_coverage, request_seconds),
        )
    ]
    return CalendarDay(
        window.model_copy(update={"precomputed_metrics": tuple(metrics)}),
        outdoor, outdoor_source, room_source, request_scope,
    )


def _weather_ready(day: CalendarDay) -> bool:
    window = day.window
    return (
        day.outdoor is not None and (window.coverage_pct or 0) >= MIN_COVERAGE
        and (window.quality_score or 0) >= MIN_COVERAGE / 100
    )


def _pair_limits(before: CalendarDay, after: CalendarDay) -> list[str]:
    reasons = [
        reason
        for left, right, reason in (
            (before.outdoor_source, after.outdoor_source, "calendar_outdoor_source_changed_or_unknown"),
            (before.room_source, after.room_source, "calendar_room_source_changed_or_unknown"),
            (before.request_scope, after.request_scope, "calendar_request_scope_changed_or_unknown"),
        )
        if left is None or right is None or left != right
    ]
    if any(metric.value is None for side in (before, after) for metric in side.window.precomputed_metrics):
        reasons.append("calendar_insufficient_observations")
    return reasons


def calendar_comparison(
    label: str, baseline: Period, current: Period, before: list[CalendarDay], after: list[CalendarDay],
    *, interventions: list[datetime],
) -> dict[str, Any]:
    before_ready = [day for day in before if _weather_ready(day)]
    after_ready = [day for day in after if _weather_ready(day)]
    candidates = []
    for left in before_ready:
        for right in after_ready:
            assert left.outdoor is not None and right.outdoor is not None
            delta = abs(left.outdoor - right.outdoor)
            if delta > MAX_WEATHER_DELTA_C or left.window.end > right.window.start:
                continue
            limits = _pair_limits(left, right)
            if any(left.window.start <= time < left.window.end or right.window.start <= time < right.window.end
                   for time in interventions):
                limits.append("calendar_intervention_within_day")
            left_dhw = left.window.context_values.get("dhw_share_pct")
            right_dhw = right.window.context_values.get("dhw_share_pct")
            similar_dhw = (isinstance(left_dhw, (int, float)) and isinstance(right_dhw, (int, float))
                           and abs(left_dhw - right_dhw) <= 15)
            similar_mode = left.window.mode is not None and left.window.mode == right.window.mode
            rank = (len(limits) + int(not similar_dhw) + int(not similar_mode), delta,
                    -right.window.start.timestamp(), -left.window.start.timestamp())
            candidates.append((rank, left, right, limits))
    used_before: set[datetime] = set()
    used_after: set[datetime] = set()
    pairs = []
    for _, left, right, limits in sorted(candidates, key=lambda candidate: candidate[0]):
        if left.window.start in used_before or right.window.start in used_after:
            continue
        pair = compare_periods(
            left.window, right.window, weather_tolerance_c=MAX_WEATHER_DELTA_C, timezone=current.timezone,
        )
        pair.metrics.sort(key=lambda metric: (WEATHER, ROOM, REQUEST).index(metric.name))
        if limits:
            pair.quality.comparable = False
            pair.status = "limited"
            pair.unknowns.extend(limits)
        if pair.status == "limited":
            pair.unknowns = [reason for reason in pair.unknowns if reason != "comparison_not_isolated"]
        pairs.append(pair.model_dump(mode="json"))
        used_before.add(left.window.start)
        used_after.add(right.window.start)
        if len(pairs) == MAX_PAIRS:
            break

    def sample(period: Period, days: list[CalendarDay], ready: list[CalendarDay]) -> dict[str, int]:
        tz = ZoneInfo(period.timezone)
        expected = (period.observed_end.astimezone(tz).date() - period.start.astimezone(tz).date()).days
        return {"elapsed_days": expected, "sampled_days": len(days), "weather_ready_days": len(ready)}

    result = {
        "label": label,
        "baseline_period": baseline.model_dump(mode="json"),
        "current_period": current.model_dump(mode="json"),
        "selection": (
            "До трёх пар разных суток. Разница среднесуточной температуры на улице не превышает 2 °C. "
            "Для каждого показателя нужно покрытие не менее 70% суток. "
            "Доля запроса рассчитана от времени, когда известен сигнал запроса отопления. "
            "Сравнение описывает выбранные сутки. На результат влияют режим, уставка, ГВС и теплопритоки."
        ),
        "sample": {"baseline": sample(baseline, before, before_ready), "current": sample(current, after, after_ready)},
        "matched_windows": pairs,
    }
    if not pairs:
        reason = "В выбранных днях не нашлось пары с разницей уличной температуры до 2 °C."
        if not before or not after:
            reason = "За один из периодов нет сохранённых отчётов за полные сутки."
        elif not before_ready or not after_ready:
            reason = "В выбранных днях одного из периодов недостаточно наблюдений за погодой."
        result["unavailable_reason"] = reason
    return result
