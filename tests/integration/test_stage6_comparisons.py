from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import MethodType

import pytest

from tests.ydb_support import make_database, seed_samples
from zont_analyzer.adapters.ydb.application import Database
from zont_analyzer.application.analysis import AnalysisService
from zont_analyzer.application.calendar_comparison import request_observation
from zont_analyzer.application.comparison_context import (
    build_comparison_context,
    ensure_calendar_comparisons,
    window_from_report,
)
from zont_analyzer.application.period_comparison import select_baseline
from zont_analyzer.application.period_schedule import schedule_signature
from zont_analyzer.config import AppConfig
from zont_analyzer.domain import MetricValue, Prediction, QualityResult, Report, TelemetryPoint
from zont_analyzer.domain.periods import SeasonBoundaries, calendar_period, season_period
from zont_analyzer.reports import render_text
from zont_analyzer.reports.period_context import render_season_comparisons


def _report(
    start: datetime,
    *,
    outdoor: float = -5,
    mode: str = "auto",
    dhw_pct: float = 5,
    room_error: float = 0.2,
    coverage: float = 95,
    weather_coverage: float = 95,
    target: float = 21,
    excluded: bool = False,
    report_id: str | None = None,
    with_prediction: bool = False,
) -> Report:
    end = start + timedelta(days=1)
    window = {
        "id": f"window:{start.isoformat()}",
        "started_at": start.isoformat(),
        "ended_at": end.isoformat(),
        "kind": "hour",
        "excluded_reasons": ["dhw"] if excluded else [],
        "signals": {
            "control_temperature": {"mean": 21.0, "slope_per_hour": -0.1},
            "room:bedroom": {"mean": 20.7},
            "setting:mode_id": {"mean": 1, "coverage_pct": 100},
            "target_temperature": {"mean": target, "coverage_pct": 100},
        },
        "facts": {
            "room_error_c": {"mean": room_error},
            "delta_t_c": {"mean": 10.0},
            "dhw_pct": {"mean": dhw_pct},
            "heating_share_pct": {"mean": 55.0},
            "flame_pct": {"mean": 0.0},
        },
    }
    windows = [window]
    if excluded:
        clean = dict(window)
        clean["excluded_reasons"] = []
        clean["started_at"] = (start + timedelta(hours=1)).isoformat()
        clean["ended_at"] = (end + timedelta(hours=1)).isoformat()
        clean["facts"] = dict(window["facts"])
        clean["facts"]["room_error_c"] = {"mean": 0.2}
        clean["facts"]["delta_t_c"] = {"mean": 10.0}
        windows.append(clean)
    temporal = {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "windows": windows,
        "signals": {
            "control_temperature": {"role": "control_temperature"},
            "setting:mode_id": {"role": "other"},
            "target_temperature": {"role": "target_temperature"},
        },
        "quality": {"outdoor_temperature": {"mean": outdoor, "coverage_pct": weather_coverage}},
        "metrics": [{
            "id": f"runtime:{start.isoformat()}",
            "name": "burner_runtime_request_ratio",
            "value": 0.5,
            "unit": "ratio",
            "source": "derived",
            "coverage_pct": coverage,
        }],
        "exclusions": {"dhw": dhw_pct / 100 * 86400},
    }
    return Report(
        id=report_id or f"report:daily:{int(start.timestamp())}:report-v2",
        kind="daily",
        period_start=start,
        period_end=end,
        generated_at=end,
        timezone="UTC",
        quality=QualityResult(
            score=coverage / 100,
            coverage_pct=coverage,
            max_gap_seconds=300,
            stuck_pct=0,
            implausible_jumps=0,
            sample_count=288,
        ),
        context={"temporal_evidence": temporal, "current_mode": {"id": mode}},
        metrics=[MetricValue(
            id=f"outdoor:{start.isoformat()}",
            name="outdoor_mean_temperature_c",
            value=outdoor,
            unit="°C",
        )],
        predictions=[
            Prediction(
                id="prediction:original",
                scenario="setting_change",
                expected_effect="Room error should decrease",
                confidence=0.7,
                confidence_basis="synthetic baseline",
                verification="Compare three complete days",
            )
        ] if with_prediction else [],
        summary="synthetic daily report",
    )


def _db(tmp_path: Path) -> Database:
    return make_database(tmp_path)


def _save(db: Database, report: Report) -> None:
    db.save_report(report, render_text(report))


def _season_report(start: datetime, end: datetime, *, year: int, season: str) -> Report:
    return Report(
        id=f"report:seasonal:{int(start.timestamp())}:report-v2",
        kind="seasonal",
        period_start=start,
        period_end=end,
        generated_at=end,
        timezone="UTC",
        quality=QualityResult(
            score=0.95,
            coverage_pct=95,
            max_gap_seconds=300,
            stuck_pct=0,
            implausible_jumps=0,
            sample_count=1000,
        ),
        context={"period": {"kind": "seasonal", "start": start.isoformat(), "end": end.isoformat(),
                             "observed_end": end.isoformat(), "timezone": "UTC", "complete": True,
                             "season": season, "year": year}},
        summary="synthetic season",
    )


@pytest.mark.ydb
def test_season_pairs_house_context_and_missing_history_are_explicit(tmp_path: Path) -> None:
    db = _db(tmp_path)
    for day in (
        date(2026, 3, 2), date(2025, 9, 2), date(2026, 9, 2), date(2026, 9, 3), date(2026, 9, 4),
    ):
        _save(db, _report(datetime.combine(day, datetime.min.time(), tzinfo=UTC)))
    boundaries = SeasonBoundaries()
    autumn = season_period(2026, "autumn", "UTC", boundaries, as_of=datetime(2026, 12, 1, tzinfo=UTC))
    current = _season_report(autumn.start, autumn.end, year=2026, season="autumn")

    def no_analysis(_start: datetime, _end: datetime) -> Report:
        raise AssertionError("no intervention means no comparison callback")

    result = build_comparison_context(db, current, autumn, boundaries=boundaries, analyze_window=no_analysis)
    labels = {item["label"] for item in result["period_comparisons"]}
    assert {"Эта весна", "Прошлая осень"} <= labels
    assert all(item.get("matched_windows") for item in result["period_comparisons"])
    assert result["house_context"]["days"] == 3
    assert result["house_context"]["thermal_inertia"]["status"] == "observational_proxy"

    winter = season_period(2027, "winter", "UTC", boundaries, as_of=datetime(2027, 3, 1, tzinfo=UTC))
    winter_report = _season_report(winter.start, winter.end, year=2027, season="winter")
    missing = build_comparison_context(db, winter_report, winter, boundaries=boundaries, analyze_window=no_analysis)
    assert any(item["label"] == "Предыдущая осень" for item in missing["period_comparisons"])
    comparison = missing["calendar_season_comparisons"][0]
    assert comparison["baseline_period"]["season"] == "winter"
    assert comparison["baseline_period"]["start"] == "2025-12-01T00:00:00Z"
    assert comparison["baseline_period"]["end"] == "2026-03-01T00:00:00Z"
    assert comparison["unavailable_reason"]


def _calendar_fixture(day: date, *, outdoor: float, room: float, active: float | None) -> Report:
    report = _report(datetime.combine(day, datetime.min.time(), tzinfo=UTC), outdoor=outdoor)
    evidence = report.context["temporal_evidence"]
    evidence["signals"]["control_temperature"]["identity"] = "room-sensor"
    evidence["signals"]["outdoor_temperature"] = {"identity": "outdoor-sensor"}
    evidence["quality"]["control_temperature"] = {"mean": room, "coverage_pct": 96}
    if active is not None:
        report.context["regulation_facts"] = {"circuits": [{
            "period_start": report.period_start.isoformat(),
            "period_end": report.period_end.isoformat(),
            "scope": "heating-circuit",
            "metrics": {"observed_request_active_seconds": {
                "value": active, "denominator": 72_000, "denominator_unit": "seconds",
            }},
        }]}
    return report


@pytest.mark.ydb
def test_archived_calendar_comparison_pairs_winter_across_years_and_persists(tmp_path: Path) -> None:
    db = _db(tmp_path)
    boundaries = SeasonBoundaries(winter="12-10", spring="03-05")
    winter = season_period(2027, "winter", "UTC", boundaries, as_of=datetime(2027, 1, 3, tzinfo=UTC))
    archived = _season_report(winter.start, winter.observed_end, year=2027, season="winter")
    archived.context.update(
        period=winter.model_dump(mode="json"),
        season_boundaries=boundaries.model_dump(),
        seasonal_overview={"retained": True}, period_comparisons=[{"label": "Прежнее сравнение"}],
    )
    archived.ai_used = True
    before = _calendar_fixture(date(2025, 12, 12), outdoor=-5, room=21, active=18_000)
    after = _calendar_fixture(date(2026, 12, 12), outdoor=-4, room=22, active=36_000)
    for saved in (before, after, archived):
        _save(db, saved)

    refreshed = ensure_calendar_comparisons(db, archived)
    comparison, = refreshed.context["calendar_season_comparisons"]
    assert comparison["baseline_period"]["start"] == "2025-12-10T00:00:00Z"
    assert comparison["baseline_period"]["end"] == "2026-03-05T00:00:00Z"
    assert comparison["current_period"]["observed_end"] == "2027-01-03T00:00:00Z"
    pair, = comparison["matched_windows"]
    assert (pair["before_start"], pair["after_start"]) == ("2025-12-12T00:00:00Z", "2026-12-12T00:00:00Z")
    assert pair["status"] == "comparable"
    request = next(metric for metric in pair["metrics"] if metric["name"] == "heating_request_time_pct")
    assert (request["before"], request["after"]) == (25, 50)
    assert refreshed.model_copy(update={"context": archived.context}) == archived
    assert refreshed.context == {**archived.context, "calendar_season_comparisons": [comparison]}
    assert db.report(archived.id) == refreshed
    assert ensure_calendar_comparisons(db, refreshed) is refreshed
    with pytest.raises(RuntimeError, match="report changed during calendar comparison refresh"):
        ensure_calendar_comparisons(db, archived)


def test_archived_calendar_comparison_skips_current_days_without_baseline() -> None:
    boundaries = SeasonBoundaries()
    winter = season_period(2027, "winter", "UTC", boundaries, as_of=datetime(2027, 1, 3, tzinfo=UTC))
    archived = _season_report(winter.start, winter.observed_end, year=2027, season="winter")
    archived.context["period"] = winter.model_dump(mode="json")

    class Catalogue:
        reads = 0
        writes = 0

        def daily_report_catalogue(self, start, end, *, timezone=None):
            assert end <= winter.start
            self.reads += 1
            return []

        def replace_context(self, original, refreshed):
            assert original is archived
            self.writes += 1
            return True

        @property
        def reports(self):
            return self

    db = Catalogue()
    assert ensure_calendar_comparisons(db, archived) is archived
    archived.context["season_boundaries"] = SeasonBoundaries(winter="12-10").model_dump()
    assert ensure_calendar_comparisons(db, archived) is archived
    assert (db.reads, db.writes) == (0, 0)
    archived.context["season_boundaries"] = boundaries.model_dump()
    archived.timezone = "Etc/GMT-2"
    assert ensure_calendar_comparisons(db, archived) is archived
    assert (db.reads, db.writes) == (0, 0)
    archived.timezone = "Etc/UTC"
    refreshed = ensure_calendar_comparisons(db, archived)
    assert (db.reads, db.writes) == (1, 1)
    comparison, = refreshed.context["calendar_season_comparisons"]
    assert comparison["unavailable_reason"]
    assert comparison["matched_windows"] == []


def test_request_observation_binds_circuit_and_requires_the_report_interval() -> None:
    report = _calendar_fixture(date(2026, 9, 2), outdoor=7, room=20, active=18_000)
    circuit = report.context["regulation_facts"]["circuits"][0]
    circuit.update(device_id="demo", circuit_id="1")
    other_circuit = circuit | {"device_id": "other", "scope": "other-scope"}
    report.context["regulation_facts"]["circuits"].append(other_circuit)
    assert request_observation(report) is None

    report.context["temporal_evidence"]["signals"]["target_temperature"]["identity"] = (
        "demo/z3k_heating_circuit/z3k_heating_circuit:1/target_temperature"
    )
    assert request_observation(report) == (18_000, 72_000, "heating-circuit")

    metric = circuit["metrics"]["observed_request_active_seconds"]
    metric["denominator_unit"] = "count"
    assert request_observation(report) is None
    metric["denominator_unit"] = "seconds"
    circuit["period_end"] = (report.period_end - timedelta(hours=1)).isoformat()
    assert request_observation(report) is None


@pytest.mark.parametrize(
    ("season", "day", "other_season", "other_day"),
    [
        ("autumn", date(2026, 9, 2), "spring", date(2026, 3, 2)),
        ("spring", date(2026, 3, 2), "autumn", date(2025, 9, 2)),
    ],
)
def test_calendar_shoulder_seasons_match_weather_and_expose_measured_values(
    season, day, other_season, other_day,
) -> None:
    reports = [
        _calendar_fixture(other_day, outdoor=7, room=20, active=0),
        _calendar_fixture(other_day + timedelta(days=1), outdoor=17, room=20, active=20_000),
        _calendar_fixture(day, outdoor=8, room=21.5, active=18_000),
        _calendar_fixture(day + timedelta(days=1), outdoor=8.5, room=21, active=None),
        _calendar_fixture(day + timedelta(days=2), outdoor=7.1, room=22, active=36_000),
    ]
    report_by_id = {report.id: report for report in reports}

    class Catalogue:
        def daily_report_catalogue(self, start, end, *, timezone=None):
            return [(report.id, report.period_start) for report in reports
                    if start <= report.period_start < report.period_end <= end]

        def report(self, report_id):
            return report_by_id[report_id]

        def intervention_history(self, **kwargs):
            return []

    boundaries = SeasonBoundaries()
    period = season_period(2026, season, "UTC", boundaries, as_of=reports[-1].period_end)
    current = _season_report(period.start, period.observed_end, year=2026, season=season)

    def no_analysis(_start: datetime, _end: datetime) -> Report:
        pytest.fail("season comparisons should only read saved daily reports")

    current.context.update(build_comparison_context(
        Catalogue(), current, period, boundaries=boundaries, analyze_window=no_analysis,
    ))
    annual, shoulder = current.context["calendar_season_comparisons"]
    assert (annual["baseline_period"]["season"], annual["baseline_period"]["year"]) == (season, 2025)
    assert annual["unavailable_reason"]
    assert shoulder["baseline_period"]["season"] == other_season
    assert len(shoulder["matched_windows"]) == 1
    pair = shoulder["matched_windows"][0]
    assert pair["status"] == "comparable"
    assert pair["after_start"] == reports[-1].period_start.isoformat().replace("+00:00", "Z")
    metrics = {metric["name"]: metric for metric in pair["metrics"]}
    assert (metrics["heating_request_time_pct"]["before"],
            metrics["heating_request_time_pct"]["after"]) == (0, 50)
    assert metrics["heating_request_time_pct"]["after_coverage_pct"] == pytest.approx(83.333333)
    assert (metrics["calendar_room_temperature_c"]["before"],
            metrics["calendar_room_temperature_c"]["after"]) == (20, 22)
    assert shoulder["current_period"]["observed_end"] == pair["after_end"]
    assert shoulder["sample"]["current"] == {"elapsed_days": 4, "sampled_days": 3, "weather_ready_days": 3}
    html = render_season_comparisons(current)
    assert "Доля времени с запросом отопления" in html
    assert "50 п. п." in html
    assert "83.33%" in html
    assert "Тот же сезон год назад" in html

    del reports[-1].context["regulation_facts"]
    del reports[2].context["regulation_facts"]
    current.context.update(build_comparison_context(
        Catalogue(), current, period, boundaries=boundaries, analyze_window=no_analysis,
    ))
    pair = current.context["calendar_season_comparisons"][1]["matched_windows"][0]
    assert pair["status"] == "limited"
    request = next(metric for metric in pair["metrics"] if metric["name"] == "heating_request_time_pct")
    assert request["before"] == 0
    assert request["after"] is None
    assert "комнате" in render_season_comparisons(current)


@pytest.mark.ydb
def test_daily_comparison_context_excludes_persisted_current_report(tmp_path: Path) -> None:
    db = _db(tmp_path)
    start = datetime(2026, 9, 2, tzinfo=UTC)
    current = _report(start)
    period = calendar_period("daily", start.date(), "UTC")
    boundaries = SeasonBoundaries()

    def no_analysis(_start: datetime, _end: datetime) -> Report:
        raise AssertionError("no intervention means no comparison callback")

    before = build_comparison_context(
        db, current, period, boundaries=boundaries, analyze_window=no_analysis,
    )
    _save(db, current)
    after = build_comparison_context(
        db, current, period, boundaries=boundaries, analyze_window=no_analysis,
    )

    assert before == after
    assert current.id not in after["house_context"]["source_report_ids"]


@pytest.mark.ydb
def test_firmware_outcome_preserves_prediction_and_second_intervention_blocks_isolation(tmp_path: Path) -> None:
    db = _db(tmp_path)
    current_start = datetime(2026, 10, 1, tzinfo=UTC)
    current = _season_report(current_start, current_start + timedelta(days=30), year=2026, season="autumn")
    original = _report(datetime(2026, 9, 1, tzinfo=UTC), with_prediction=True, report_id="report:original")
    _save(db, original)
    interventions = [
        {
            "intervention_id": "firmware-update", "recommendation_id": "rec-1",
            "recorded_at": current_start.isoformat(), "temporal_boundary": "2026-09-10T10:00:00+00:00",
            "owner_note": "updated", "experiment": {
                "category": "firmware_update", "before": "642", "after": "678",
                "performed_at": "2026-09-10T10:00:00+00:00",
            },
        },
        {
            "intervention_id": "firmware-rollback", "recommendation_id": "rec-2",
            "recorded_at": current_start.isoformat(), "temporal_boundary": "2026-09-12T10:00:00+00:00",
            "owner_note": "rollback", "experiment": {
                "category": "firmware_rollback", "before": "678", "after": "642",
                "performed_at": "2026-09-12T10:00:00+00:00",
            },
        },
    ]
    db.intervention_history = MethodType(lambda self, **_kwargs: interventions, db)  # type: ignore[method-assign]
    db.recommendation = MethodType(
        lambda self, _id: {"report_id": original.id, "hypothesis": "firmware changes cycling"}, db
    )  # type: ignore[method-assign]
    calls: list[tuple[datetime, datetime]] = []

    def analyze_window(start: datetime, end: datetime) -> Report:
        calls.append((start, end))
        return _report(start)

    boundaries = SeasonBoundaries()
    result = build_comparison_context(db, current, season_period(2026, "autumn", "UTC", boundaries,
                                                                 as_of=current.period_end),
                                      boundaries=boundaries, analyze_window=analyze_window)
    assert len(calls) <= 4
    outcome = result["intervention_outcomes"][0]
    assert outcome["experiment"]["before"] == "642"
    assert outcome["previous_prediction"][0]["id"] == "prediction:original"
    assert outcome["comparison"]["status"] == "limited"
    assert "second_intervention_between_windows" in outcome["comparison"]["confounders"]


def test_stale_weather_and_changed_target_profile_make_daily_baseline_unavailable() -> None:
    start = datetime(2026, 9, 2, tzinfo=UTC)
    current = _report(start, target=22)
    stale = _report(start - timedelta(days=2), weather_coverage=40)
    assert select_baseline(window_from_report(current), [window_from_report(stale)]) is None

    matched_weather = _report(start - timedelta(days=2), weather_coverage=95, target=21)
    assert select_baseline(window_from_report(current), [window_from_report(matched_weather)]) is None


def test_excluded_windows_do_not_contribute_room_or_delta_t_facts(tmp_path: Path) -> None:
    del tmp_path
    report = _report(datetime(2026, 9, 2, tzinfo=UTC), room_error=9, excluded=True)
    window = window_from_report(report)
    room_error = next(item for item in window.precomputed_metrics if item.name == "room_error_c")
    delta_t = next(item for item in window.precomputed_metrics if item.name == "delta_t_c")
    assert room_error.value == 0.2
    assert delta_t.value == 10


@pytest.mark.ydb
def test_telemetry_revision_changes_only_for_new_or_corrected_data_and_invalidates_signature(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    start = datetime(2026, 9, 2, tzinfo=UTC)
    point = TelemetryPoint(
        device_id="1", source_type="synthetic", entity_id="room", metric_key="temperature",
        timestamp_utc=start, value_num=21.0, unit="°C",
    )
    seed_samples(db, [point], {"room": "room_temperature"})
    end = start + timedelta(days=1)
    revision = db.period_data_revision(start, end)
    analysis = AnalysisService(db, AppConfig())
    period = calendar_period("daily", start.date(), analysis.config.home.timezone)
    signature_before = schedule_signature(analysis, period)
    seed_samples(db, [point], {"room": "room_temperature"})
    assert db.period_data_revision(start, end) == revision

    corrected = point.model_copy(update={"value_num": 22.0})
    seed_samples(db, [corrected], {"room": "room_temperature"})
    changed = db.period_data_revision(start, end)
    assert changed != revision
    assert schedule_signature(analysis, period) != signature_before
