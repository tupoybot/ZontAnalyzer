"""Operational heating is independent of the calendar and hot water."""

from datetime import UTC, date, datetime, timedelta

import pytest

from zont_analyzer.analytics.evidence import StateSample, boiler_heating_hours
from zont_analyzer.application.heating_season import WEEK, heating_seasons, weekly_observation
from zont_analyzer.domain import QualityResult, Report
from zont_analyzer.domain.periods import calendar_period

MONDAY = date(2026, 12, 7)


def observation(share: float, *, duration: float = 168) -> dict[str, float]:
    heating = duration * share / 100
    return {"heating": heating, "known": duration, "flame": heating / 2, "dhw": 4,
            "first": 0, "last": duration if heating else 0}


def weeks(*shares: float | None) -> list[dict]:
    return [{"kind": "weekly", "timezone": "UTC", "start": (MONDAY + i * WEEK).isoformat(),
             "end": (MONDAY + (i + 1) * WEEK).isoformat(),
             "_boiler": observation(share) if share is not None else None}
            for i, share in enumerate(shares)]


def weekly_report(day: date, share: float, zone: str = "UTC") -> Report:
    period = calendar_period("weekly", day, zone)
    return Report(
        id=f"week-{day}", kind="weekly", timezone=zone, period_start=period.start, period_end=period.end,
        generated_at=period.end, summary="Недельное наблюдение",
        quality=QualityResult(score=1, coverage_pct=100, max_gap_seconds=0, stuck_pct=0, implausible_jumps=0,
                              sample_count=100),
        context={"period": period.model_dump(mode="json"),
                 "boiler_heating": observation(share, duration=(period.end-period.start).total_seconds() / 3600)},
    )


def test_boiler_activity_includes_burner_pauses_and_excludes_hot_water_ambiguity_and_gaps() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    samples = [StateSample(start + timedelta(minutes=minute), frozenset(flags.split()), "boiler")
               for minute, flags in [(0, "ch"), (1, "ch fl"), (2, "dhw fl"), (3, "dhw ch fl"),
                                     (4, "fl"), (5, ""), (6, "ch"), (20, "ch")]]
    actual = boiler_heating_hours(samples, start, start + timedelta(minutes=21))
    assert actual == pytest.approx({"heating": 2/60, "flame": 1/60, "dhw": 1/60, "known": 4/60,
                                    "first": 0, "last": 2/60})


def test_new_year_and_short_thaw_do_not_split_the_season_and_histories_compare() -> None:
    series = weeks(0, 10, 10, 20, 0, 1, 56, 6, 3, 0, 3, *([0] * 40), 20, 30, 50)
    past, current = heating_seasons(series, "UTC")
    assert (past["years"], current["years"], current["previous"][0]["years"]) == (
        "2026/2027", "2027/2028", "2026/2027",
    )
    assert (past["start"], past["start_confirmed_at"]) == ("2026-12-14", "2027-01-04")
    assert (past["end"], past["end_confirmed_at"]) == ("2027-02-01", "2027-02-22")
    assert past["duration_days"] == 49
    assert current["status"] == "ongoing" and current["duration_days"] is None
    assert current["previous"][0]["duration_days"] == 49
    assert "weeks" not in current["previous"][0] and current["start"] > past["end"]


@pytest.mark.parametrize("pause", [1, 2, 3])
def test_two_cold_weeks_are_included_only_if_followed_by_sustained_heating_after_short_pause(pause: int) -> None:
    trial = [0, 30, 23, *([0] * pause)]
    assert heating_seasons(weeks(*trial), "UTC")[0]["status"] == "insufficient"
    season, = heating_seasons(weeks(*trial, 20, 50, 60), "UTC")
    assert season["start"] == (MONDAY + WEEK * (1 if pause < 3 else 3 + pause)).isoformat()
    assert season["start_confirmed_at"] == (MONDAY + WEEK * (6 + pause)).isoformat()


def test_fourteen_days_straddling_three_calendar_weeks_do_not_confirm_a_season() -> None:
    entries = weeks(0, 15, 50, 15, 0, 0, 0)
    entries[1]["_boiler"]["first"] = entries[3]["_boiler"]["last"] = 72
    season, = heating_seasons(entries, "UTC")
    assert season["status"] == "insufficient" and season["start"] is None


def test_candidate_after_closed_season_is_visible_without_claiming_another_start() -> None:
    series = weeks(0, 20, 30, 40, 0, 1, 0, 0, 60, 30)
    closed, trial = heating_seasons(series, "UTC")
    assert closed["status"] == "ended"
    assert trial["status"] == "insufficient" and trial["start_confirmed_at"] is None
    assert trial["years"] is None
    assert trial["previous"][0]["end"] == closed["end"]
    assert len(heating_seasons(weeks(0, 20, 30, 40, 0, 1, 0, 0, 60, 30, 0, 0, 0), "UTC")) == 1


def test_no_flame_and_an_unresolved_historical_range_cannot_confirm_boundaries() -> None:
    series = weeks(0, 90, 90, 90)
    for row in series:
        row["_boiler"]["flame"] = 0
    assert heating_seasons(series, "UTC")[0]["status"] == "insufficient"
    series = weeks(0, 20, 30, 40, 0, 0, 0)
    for row in series[-3:]:
        row["_boiler"]["upper"] = 50
    season, = heating_seasons(series, "UTC")
    assert season["status"] == "uncertain" and season["end_confirmed_at"] is None


def test_gaps_break_confirmation_and_do_not_create_cold_or_warm_weeks() -> None:
    assert heating_seasons(weeks(0, 80, 0, 0, 0), "UTC")[0]["status"] == "insufficient"
    entries = weeks(0, 25, 30, None, 45, 50, 50, 0, None, 0, 0, 0)
    del entries[3]
    season, = heating_seasons(entries, "UTC")
    assert season["start"] is None and season["end"] is None and season["duration_days"] is None
    assert season["observed_start"] == "2027-01-04" and season["end_confirmed_at"] is not None
    assert season["years"] == "2026/2027"
    before, after = heating_seasons(weeks(30, 30, 40, None, None, None, 30, 40, 50), "UTC")
    assert before["status"] == "uncertain" and before["end"] is None
    assert after["start"] is None and after["status"] == "ongoing"


def test_coverage_denominator_and_local_dst_week() -> None:
    day = date(2026, 3, 23)
    report = weekly_report(day, 25, "Europe/Berlin")
    data = weekly_observation(report)
    assert data is not None and data["known"] == 167
    entry = {"kind": "weekly", "timezone": report.timezone, "start": day.isoformat(),
             "end": (day + WEEK).isoformat(), "_boiler": data}
    row = heating_seasons([entry], report.timezone)[0]["weeks"][0]
    assert row["coverage_pct"] == 100 and row["heating_pct"] == 25
    entries = weeks(0, 10, 20, 20)
    entries[1]["_boiler"] = observation(10, duration=134.4)
    assert heating_seasons(entries, "UTC")[0]["start"] == "2026-12-14"
    entries[1]["_boiler"] = observation(10, duration=134.3)
    assert heating_seasons(entries, "UTC")[0]["start"] is None


def test_legacy_observations_do_not_mask_incomplete_or_corrupt_current_data() -> None:
    report = weekly_report(MONDAY, 30)
    report.context["gas"] = {"heating_flame_hours": 20, "flame_hours": 32, "dhw_flame_hours": 10,
                             "purpose_unknown_flame_hours": 2, "observed_hours": 162}
    assert weekly_observation(report) == report.context["boiler_heating"]
    report.context["boiler_heating"]["known"] = 180
    assert weekly_observation(report) is None
    del report.context["boiler_heating"]
    assert weekly_observation(report) == {"heating": 20, "upper": 150, "flame": 20, "dhw": 10, "known": 160}
    report.context["temporal_evidence"] = {"metrics": [
        {"name": "burner_runtime_request_ratio", "denominator_unit": "active_request_seconds",
         "denominator": 40 * 3600},
        {"name": "burner_starts_per_observed_hour", "denominator_unit": "observed_hour", "denominator": 135},
    ]}
    bound = weekly_observation(report)
    assert bound is not None and bound["heating"] == 32 and 73 <= bound["upper"] < 74
    report.context["gas"]["heating_flame_hours"] = 32
    assert weekly_observation(report) is None
    report.context["gas"]["heating_flame_hours"] = 20
    report.context["period"]["complete"] = False
    assert weekly_observation(report) is None
