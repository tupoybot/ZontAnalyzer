"""Heating seasons from observed central heating at the boiler, without an AI job."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from math import fsum, isclose, isfinite
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from zont_analyzer.application.gas_aggregation import VERSION as DAILY_GAS_VERSION
from zont_analyzer.domain import Report
from zont_analyzer.domain.periods import calendar_period, midnight

VERSION = "heating-season-v1"
WEEK = timedelta(weeks=1)
MIN_COVERAGE = 80
START_PCT = 10
END_PCT = 3
CONFIRM_WEEKS = 3
MAX_COMPARISONS = 3
HOURS = ("heating_flame_hours", "dhw_flame_hours", "purpose_unknown_flame_hours",
         "flame_hours", "observed_hours")


class HeatingReport(BaseModel):
    """Derived archive document. It has no recommendations or analytical job ID."""

    kind: Literal["heating"] = "heating"
    algorithm_version: str = VERSION
    period_start: datetime
    period_end: datetime
    timezone: str
    generated_at: datetime
    ai_used: Literal[False] = False
    context: dict[str, Any]


def _hours(gas: dict[str, Any], duration: float) -> list[float] | None:
    values: list[float] = []
    for key in HOURS:
        value = gas.get(key)
        if not isinstance(value, (float, int)) or isinstance(value, bool) or not isfinite(value) or value < 0:
            return None
        values.append(float(value))
    heating, dhw, unknown, flame, observed = values
    if (observed > duration + 1e-6 or flame > observed + 1e-6
            or not isclose(heating + dhw + unknown, flame, abs_tol=1e-6)):
        return None
    # Off and DHW are known non-heating time. Unattributed flame is unknown.
    return [heating, dhw, unknown, max(0.0, min(duration, observed) - unknown)]


def weekly_observation(report: Report) -> dict[str, float] | None:
    """Store a compact observation, never fill a gap with another signal."""
    first = report.period_start.astimezone(ZoneInfo(report.timezone)).date()
    week = calendar_period("weekly", first, report.timezone)
    if (report.kind != "weekly" or report.generated_at < week.end
            or (report.period_start, report.period_end) != (week.start, week.end)
            or report.context.get("period", {}).get("complete") is False):
        return None
    duration = (week.end - week.start).total_seconds() / 3600
    if "boiler_heating" in report.context:
        source = report.context["boiler_heating"]
        if not isinstance(source, dict):
            return None
        result: dict[str, float] = {}
        for key in ("heating", "flame", "dhw", "known", "first", "last"):
            value = source.get(key)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(value):
                return None
            result[key] = float(value)
        if (not 0 <= result["flame"] <= result["heating"] <= result["known"] <= duration
                or not 0 <= result["dhw"] <= result["known"] - result["heating"] + 1e-6
                or not 0 <= result["first"] <= result["last"] <= duration
                or result["heating"] > result["last"] - result["first"] + 1e-6):
            return None
        return result

    # Legacy weeks contain a complete partition of flame hours but no
    # whole-week CH counter. Keep them distinguishable even in mixed seasons.
    hours = _legacy_hours(report, first, duration)
    if hours is None:
        return None
    flame, dhw, _, known = hours
    lower, upper = flame, known - dhw
    # Older evidence recorded CH seconds only outside exclusions (transitions,
    # DHW, etc.). They overlap the flame counter. Never add those counters or
    # interpret the excluded time as zero heating. Account for rounding of the
    # observed-hour denominator and possibly different observed intervals.
    metrics = {row["name"]: row for row in report.context.get("temporal_evidence", {}).get("metrics", [])
               if isinstance(row, dict) and isinstance(row.get("name"), str)}
    active = metrics.get("burner_runtime_request_ratio", {})
    observed = metrics.get("burner_starts_per_observed_hour", {})
    seconds, valid = active.get("denominator"), observed.get("denominator")
    if (active.get("denominator_unit") == "active_request_seconds"
            and observed.get("denominator_unit") == "observed_hour"
            and isinstance(seconds, (float, int)) and not isinstance(seconds, bool)
            and isinstance(valid, (float, int)) and not isinstance(valid, bool)
            and 0 <= seconds / 3600 <= valid + 0.0001 <= duration + 0.0001):
        lower = max(lower, seconds / 3600 - (duration - known))
        upper = min(upper, duration - valid + 0.0001 + seconds / 3600)
    if lower > upper + 1e-6:
        return None
    return {"heating": lower, "upper": max(lower, upper), "flame": flame, "dhw": dhw, "known": known}


def _legacy_hours(report: Report, first: date, duration: float) -> list[float] | None:
    gas = report.context.get("gas")
    if not isinstance(gas, dict) or gas.get("complete") is False:
        return None
    if gas.get("algorithm_version") != DAILY_GAS_VERSION:
        # Older reports integrated the full week directly. Their daily volume
        # records do not contain a breakdown of burner hours.
        return _hours(gas, duration)
    # The gas summary can include a day with measured volume but no known
    # burner purpose. Include its observation time only with a full partition.
    daily = gas.get("daily")
    if not isinstance(daily, list) or len(daily) != 7:
        return None
    parts = []
    for offset, row in enumerate(daily):
        period = calendar_period("daily", first + timedelta(days=offset), report.timezone)
        if not isinstance(row, dict) or row.get("complete") is False:
            continue
        try:
            if (datetime.fromisoformat(row["start"]) != period.start
                    or datetime.fromisoformat(row["end"]) != period.end):
                continue
        except (ValueError, KeyError, TypeError):
            continue
        values = _hours(row, (period.end - period.start).total_seconds() / 3600)
        if values is not None:
            parts.append(values)
    return [fsum(column) for column in zip(*parts, strict=True)] if parts else None


def _week(day: date, hours: dict[str, float] | None, timezone: str) -> dict[str, Any]:
    duration = (midnight(day + WEEK, timezone) - midnight(day, timezone)).total_seconds() / 3600
    hours = hours or {}
    known = hours.get("known", 0.0)
    heating = hours.get("heating")
    coverage = min(100.0, 100 * known / duration)
    share = min(100.0, 100 * heating / known) if known and heating is not None else None
    upper = 100 * hours["upper"] / known if known and "upper" in hours else share
    state = "missing"
    if share is not None and coverage >= MIN_COVERAGE:
        if share >= START_PCT and hours["flame"] > 0:
            state = "high"
        elif upper is not None and upper <= END_PCT:
            state = "low"
        elif upper is not None and END_PCT < share <= upper < START_PCT:
            state = "middle"
    return {"start": day.isoformat(), "heating_hours": heating, "dhw_hours": hours.get("dhw"),
            "source": "lower_bound" if "upper" in hours else "ch" if hours else None, "upper_pct": upper,
            "flame_hours": hours.get("flame"), "unknown_hours": max(0, duration - known),
            "known_hours": known, "coverage_pct": coverage, "heating_pct": share, "state": state}


def heating_seasons(entries: list[dict[str, Any]], timezone: str) -> list[dict[str, Any]]:
    """Fold compact, completed local weeks; January is an ordinary observation."""
    observations = {}
    for entry in entries:
        if entry["kind"] != "weekly":
            continue
        day = date.fromisoformat(entry["start"])
        if day.weekday() or entry["end"] != (day + WEEK).isoformat():
            continue
        source = entry["timezone"]
        same_window = all(midnight(d, timezone) == midnight(d, source) for d in (day, day + WEEK))
        observations[day] = entry.get("_boiler") if same_window else None
    if not observations:
        return []

    weeks: list[dict[str, Any]] = []
    previous_day: date | None = None
    for day, values in sorted(observations.items()):
        if previous_day is not None:
            # Three blind weeks could hide a complete change of state. Never
            # join episodes across such a gap or expand years of missing data.
            for index in range(1, min((day - previous_day) // WEEK, CONFIRM_WEEKS + 1)):
                weeks.append(_week(previous_day + index * WEEK, None, timezone))
        weeks.append(_week(day, values, timezone))
        previous_day = day

    result: list[dict[str, Any]] = []
    first: int | None = None
    run = 0
    confirmed: str | None = None
    pending: int | None = None

    def append(left: int, right: int, status: str, *, through: int) -> None:
        start = date.fromisoformat(weeks[left]["start"])
        end = date.fromisoformat(weeks[right - 1]["start"]) + WEEK
        starts = status != "insufficient" and left > 0 and weeks[left - 1]["state"] != "missing"
        ends = status == "ended" and weeks[right - 1]["state"] != "missing"
        # The July convention names the winter even if history starts in
        # January. It never splits, starts or ends a measured episode.
        year = start.year - int(start.month < 7)
        result.append({
            "years": f"{year}/{year + 1}" if status != "insufficient" else None,
            "observed_start": start.isoformat(), "observed_end": end.isoformat(),
            "status": "uncertain" if status == "ended" and not ends else status,
            "start": start.isoformat() if starts else None, "end": end.isoformat() if ends else None,
            "start_confirmed_at": confirmed if status != "insufficient" else None,
            "end_confirmed_at": (end + CONFIRM_WEEKS * WEEK).isoformat() if status == "ended" else None,
            "duration_days": (end - start).days if starts and ends else None,
            "weeks": weeks[left:through],
            "previous": [{k: v for k, v in old.items() if k not in {"weeks", "previous"}}
                         for old in reversed(result[-MAX_COMPARISONS:])],
        })

    for index, week in enumerate(weeks):
        state = week["state"]
        run = run + 1 if index and weeks[index - 1]["state"] == state else 1
        if first is None and state == "high" and run == 1:
            pending = index
        if state == "missing" or (state != "high" and run >= CONFIRM_WEEKS):
            pending = None
        if run < CONFIRM_WEEKS:
            continue
        onset = index + 1 - CONFIRM_WEEKS
        if first is None and state == "high":
            # A fortnight can straddle three Mondays. Where the actual CH
            # edges survive, require activity more than a fortnight apart.
            onset = index + 1 - run
            left_day = date.fromisoformat(weeks[onset]["start"])
            right_day = date.fromisoformat(week["start"])
            left, right = observations[left_day], observations[right_day]
            if left and right and "first" in left and "last" in right:
                span = (midnight(right_day, timezone) - midnight(left_day, timezone)
                        + timedelta(hours=right["last"] - left["first"]))
                if span <= WEEK * 2:
                    continue
            first = onset
            # Two active weeks, then a short thaw and sustained heating:
            # date the season back to that first pair, never across a gap.
            for pause in (1, 2):
                earlier = onset - pause - 2
                if (earlier >= 0 and all(w["state"] == "high" for w in weeks[earlier:earlier + 2])
                        and all(w["state"] in {"low", "middle"} for w in weeks[earlier + 2:onset])):
                    first = earlier
                    while first > 0 and weeks[first - 1]["state"] == "high":
                        first -= 1
                    break
            confirmed = (right_day + WEEK).isoformat()
            pending = None
        elif first is not None and state in {"low", "missing"}:
            append(first, onset, "ended" if state == "low" else "uncertain", through=index + 1)
            first = None
    if first is not None:
        append(first, len(weeks), "uncertain" if weeks[-1]["state"] == "missing" else "ongoing",
               through=len(weeks))
    elif not result and (len(weeks) >= CONFIRM_WEEKS or any(row["known_hours"] for row in weeks)):
        append(0, len(weeks), "insufficient", through=len(weeks))
    elif result and pending is not None:
        append(pending, len(weeks), "insufficient", through=len(weeks))
    return result


def heating_document(data: dict[str, Any], timezone: str, now: datetime) -> HeatingReport:
    start = midnight(date.fromisoformat(data["observed_start"]), timezone)
    end = midnight(date.fromisoformat(data["observed_end"]), timezone)
    return HeatingReport(
        period_start=start, period_end=end, timezone=timezone, generated_at=now.astimezone(UTC),
        context={"period": {"complete": data["duration_days"] is not None, "end": end.isoformat()},
                 "heating_season": data},
    )
