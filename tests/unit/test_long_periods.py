from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.ydb_support import make_database
from zont_analyzer.adapters.ydb.application import Database
from zont_analyzer.application.long_periods import aggregate_long_period
from zont_analyzer.application.seasonal_overview import (
    build_seasonal_overview,
    build_seasonal_report_context,
    ensure_seasonal_overview,
)
from zont_analyzer.domain import DetectedEvent, MetricValue, QualityResult, Report
from zont_analyzer.domain.periods import Period, midnight


def _db(tmp_path: Path) -> Database:
    return make_database(tmp_path)


def _period(start: datetime, end: datetime, *, timezone: str = "UTC") -> Period:
    return Period(
        kind="seasonal",
        start=start,
        end=end,
        observed_end=end,
        timezone=timezone,
        complete=True,
        season="spring",
        year=start.year,
    )


def _daily(
    start: datetime,
    end: datetime,
    *,
    count: float,
    outdoor: float,
    ratio: float,
    denominator: float,
    quality: float = 0.8,
    target: float | None = None,
    summary: str = "DAILY AI TEXT MUST NOT BE COPIED",
) -> Report:
    stamp = int(start.timestamp())
    return Report(
        id=f"report:daily:{stamp}:report-v2",
        kind="daily",
        period_start=start,
        period_end=end,
        generated_at=end,
        timezone="America/New_York" if (end - start) != timedelta(days=1) else "UTC",
        quality=QualityResult(
            score=quality,
            coverage_pct=quality * 100,
            max_gap_seconds=300,
            stuck_pct=2,
            implausible_jumps=1,
            sample_count=100,
        ),
        metrics=[
            MetricValue(id=f"count:{stamp}", name="dhw_episode_count", value=count, unit="count"),
            MetricValue(
                id=f"outdoor:{stamp}", name="outdoor_mean_temperature_c", value=outdoor, unit="°C"
            ),
        ],
        events=[
            DetectedEvent(
                id=f"event:{stamp}", kind="dhw_reheat_episode", started_at=start, ended_at=start
            )
        ],
        context={
            "sensors": {"control": "room"},
            "dhw_interaction": {"current_mode": "comfort"},
            "reliability": {"uptime": "daily-only"},
            "temporal_evidence": {
                "signals": {
                    "control_temperature": {"role": "control_temperature"},
                    "outdoor_temperature": {"role": "outdoor_temperature"},
                },
                "quality": {
                    "control_temperature": {"coverage_pct": quality * 100},
                    "outdoor_temperature": {"coverage_pct": quality * 100},
                    **(
                        {"target_temperature": {"coverage_pct": quality * 100, "mean": target}}
                        if target is not None
                        else {}
                    ),
                },
                "metrics": [
                    {
                        "id": f"ratio:{stamp}",
                        "name": "burner_runtime_request_ratio",
                        "value": ratio,
                        "unit": "ratio",
                        "source": "derived",
                        "denominator": denominator,
                        "denominator_unit": "active_request_seconds",
                        "coverage_pct": quality * 100,
                    },
                    {
                        "id": f"cycle:{stamp}",
                        "name": "burner_cycle_median_seconds",
                        "value": 300 + count,
                        "unit": "seconds",
                        "source": "derived",
                    },
                ],
                "windows": [],
            },
        },
        summary=summary,
        ai_used=True,
    )


def _save(db: Database, report: Report) -> None:
    db.save_report(report, report.summary)


def test_seasonal_overview_uses_local_days_and_keeps_measurement_scopes_separate() -> None:
    zone = "America/New_York"
    start = midnight(date(2026, 3, 7), zone)
    observed_end = midnight(date(2026, 4, 2), zone) + timedelta(hours=12)
    period = Period(
        kind="seasonal", season="spring", year=2026, timezone=zone, start=start,
        end=midnight(date(2026, 6, 1), zone), observed_end=observed_end, complete=False,
    )

    def day(month: int, number: int, *, sensor: str, temp: float, coverage: float) -> Report:
        selected = date(2026, month, number)
        left, right = midnight(selected, zone), midnight(selected + timedelta(days=1), zone)
        report = _daily(left, right, count=0, outdoor=-8, ratio=0, denominator=0)
        evidence = report.context["temporal_evidence"]
        evidence["signals"]["control_temperature"]["identity"] = sensor
        evidence["quality"]["control_temperature"] = {"mean": temp, "coverage_pct": coverage}
        return report

    first = day(3, 7, sensor="control-a", temp=20, coverage=100)
    transition = day(3, 8, sensor="control-a", temp=22, coverage=50)
    changed = day(3, 10, sensor="control-b", temp=15, coverage=100)
    april = day(4, 1, sensor="control-b", temp=22, coverage=100)
    first.context.update(period_target_mean_c=0, period_target_coverage_pct=100)
    first.context["temporal_evidence"]["quality"]["outdoor_temperature"]["coverage_pct"] = 100
    transition.context.update(period_target_mean_c=20, period_target_coverage_pct=50)
    transition.context["temporal_evidence"]["quality"]["outdoor_temperature"] = {
        "mean": 0, "coverage_pct": 50,
    }
    changed.context["current_target_c"] = 99
    changed.context["temporal_evidence"]["quality"]["outdoor_temperature"] = {"coverage_pct": 0}
    first.context["gas"] = {
        "status": "estimated", "scope": "boiler", "volume_m3": 0,
        "model_version": "fixture-version", "model": {"validation_relative_error": 0.08, "heldout_interval_count": 4},
        "coverage_pct": 100, "heating_flame_hours": 0, "lower_m3": 0, "upper_m3": 2,
        "cost": {"status": "available", "amounts": [{"amount": "0", "currency": "RUB"}], "coverage_pct": 100},
    }
    transition.context["gas"] = {
        "status": "measured", "scope": "whole_meter", "volume_m3": 14,
        "model_version": "fixture-version", "model": {"validation_relative_error": 0.08, "heldout_interval_count": 4},
        "coverage_pct": 100, "heating_flame_hours": 3, "lower_m3": 14, "upper_m3": 14,
        "cost": {"status": "available", "amounts": [{"amount": "27.40", "currency": "RUB"}], "coverage_pct": 100},
        "purpose_split": {"status": "estimated", "scope": "modelled_boiler", "total_modelled_m3": 5},
    }
    db = Mock(spec=Database)
    db.daily_reports.side_effect = lambda *args, **kwargs: iter([first, transition, changed, april])

    context = aggregate_long_period(db, period).context
    overview = context["seasonal_overview"]
    db.daily_reports.assert_called_once_with(start, observed_end, timezone=zone)
    assert build_seasonal_overview(db, period) == overview
    assert (overview["expected_days"], overview["included_days"]) == (26, 4)
    days = {row["day"]: row for row in overview["days"]}
    assert days["2026-03-07"]["target_c"] == 0
    assert days["2026-03-08"]["outdoor_c"] == 0
    assert days["2026-03-09"]["room_c"] is None
    assert days["2026-03-10"]["target_c"] is None
    assert days["2026-03-07"]["room_segment"] == days["2026-03-08"]["room_segment"]
    assert days["2026-03-10"]["room_segment"] != days["2026-03-08"]["room_segment"]
    assert "2026-04-02" not in days
    march, april_row = overview["months"]
    assert (march["month"], march["expected_days"], march["included_days"]) == ("2026-03", 25, 3)
    assert march["room_mixed_sources"] and march["room_c"] is None
    assert march["target_c"] == pytest.approx((20 * 11.5) / (24 + 11.5), abs=0.0001)
    assert march["outdoor_c"] == pytest.approx((-8 * 24) / (24 + 11.5), abs=0.0001)
    assert march["heating_days"] == 2 and march["heating_flame_hours"] == 3
    assert (march["gas_volume_m3"], march["gas_included_days"]) == (14, 2)
    assert march["gas_totals"] == [
        {"scope": "boiler", "days": 1, "volume_m3": 0},
        {"scope": "whole_meter", "days": 1, "volume_m3": 14},
    ]
    assert (april_row["month"], april_row["expected_days"], april_row["room_c"]) == ("2026-04", 1, 22)
    assert april_row["start"] == midnight(date(2026, 4, 1), zone).isoformat()
    assert april_row["end"] == observed_end.isoformat()
    assert april_row["gas_volume_m3"] is None
    selected = overview["gas_selected_total"]
    assert context["gas"]["volume_m3"] == selected["volume_m3"] == 14
    assert context["gas"]["scope"] == "mixed"
    assert context["gas"]["status"] == "partial"
    assert march["gas_source"] == april_row["gas_source"] == "daily_edge"
    db.report.assert_not_called()
    assert (selected["volume_m3"], selected["included_days"], selected["expected_days"]) == (14, 2, 26)
    accuracy = selected["accuracy"]
    assert (accuracy["measured_days"], accuracy["estimated_days"]) == (1, 1)
    assert (accuracy["lower_m3"], accuracy["upper_m3"]) == (14, 16)
    assert accuracy["model_validation"] == [{"estimated_days": 1, "relative_error_pct": 8, "heldout_interval_count": 4}]
    assert accuracy["uncertainty_pct"] is None and accuracy["mixed_scopes"]
    assert march["gas_cost"]["amounts"] == [{"currency": "RUB", "amount": "27.4"}]
    assert context["gas"]["cost"]["amounts"] == march["gas_cost"]["amounts"]
    assert not context["gas"]["complete"]
    assert march["gas_accuracy"]["telemetry_coverage_pct"] == pytest.approx(100 * 47 / (25 * 24 - 1), abs=0.01)

    april.context["gas"] = {"status": "estimated", "scope": "boiler", "volume_m3": 2, "lower_m3": 0, "upper_m3": 1}
    partial = build_seasonal_overview(db, period)["gas_selected_total"]
    assert (partial["volume_m3"], partial["included_days"]) == (16, 3)
    assert partial["accuracy"]["lower_m3"] is None and partial["accuracy"]["upper_m3"] is None

    early = aggregate_long_period(db, period)
    db.reports = Mock()
    assert early.period_end == period.observed_end
    assert not ensure_seasonal_overview(db, early, force=True).context["gas"]["complete"]


def test_seasonal_gas_uses_saved_monthly_card_values_and_refreshes_when_a_month_changes() -> None:
    zone = "Europe/Samara"
    starts = [midnight(date(2026, month, 1), zone) for month in (9, 10, 11, 12)]
    period = _period(starts[0], starts[-1], timezone=zone)
    period = period.model_copy(update={"season": "autumn"})

    def cost(amount: str, currency: str) -> dict:
        return {"status": "available", "amounts": [{"amount": amount, "currency": currency}], "coverage_pct": 100}

    reports = {}
    for start, end, volume, saved_cost in zip(
        starts[:-1], starts[1:], (10, 0, 5), (cost("12.34", "RUB"), cost("0", "RUB"), cost("4.56", "EUR")),
        strict=True,
    ):
        source = _daily(start, end, count=0, outdoor=0, ratio=0, denominator=0)
        source = source.model_copy(update={
            "kind": "monthly", "timezone": zone, "id": f"report:monthly:{int(start.timestamp())}:report-v2",
        })
        source.context["gas"] = {
            "status": "estimated", "scope": "boiler", "volume_m3": volume, "cost": saved_cost,
            "coverage_pct": 100, "lower_m3": 0, "upper_m3": volume * 2,
            "purpose_split": {
                "scope": "modelled_boiler", "status": "estimated",
                "components": {"heating": {"volume_m3": volume, "cost": saved_cost}},
            },
        }
        reports[source.id] = source

    decoy = _daily(starts[0], starts[0] + timedelta(days=1), count=0, outdoor=0, ratio=0, denominator=0)
    decoy.context["gas"] = {"status": "measured", "scope": "whole_meter", "volume_m3": 999}
    db = Mock(spec=Database)
    db.daily_reports.side_effect = lambda *args, **kwargs: iter([decoy])
    db.report.side_effect = reports.get
    context = build_seasonal_report_context(db, period)

    assert [call.args[0] for call in db.report.call_args_list] == list(reports)
    gas = context["gas"]
    assert gas["volume_m3"] == 15
    assert gas["cost"]["amounts"] == [{"currency": "EUR", "amount": "4.56"}, {"currency": "RUB", "amount": "12.34"}]
    assert gas["cost"]["currency_status"] == "mixed"
    assert gas["purpose_split"]["components"]["heating"]["volume_m3"] == 15
    assert gas["purpose_split"]["components"]["heating"]["cost"]["amounts"] == gas["cost"]["amounts"]
    months = context["seasonal_overview"]["months"]
    assert [row["gas_source"] for row in months] == ["monthly_report"] * 3
    assert [row["gas_volume_m3"] for row in months] == [10, 0, 5]
    assert months[1]["gas_cost"]["amounts"] == [{"currency": "RUB", "amount": "0"}]
    assert gas["observed_days"] == 91
    assert gas["upper_m3"] == 30

    # A full month with unavailable prices still contributes its gas volume.
    first, _middle, last = reports
    del reports[last].context["gas"]["cost"]
    updated = build_seasonal_report_context(db, period)
    assert updated["gas"]["volume_m3"] == 15
    assert updated["gas"]["cost"]["status"] == "partial"
    assert updated["gas"]["cost"]["amounts"] == [{"currency": "RUB", "amount": "12.34"}]

    # Losing a complete month must not trigger a fallback to the day's 999 m³.
    del reports[first]
    old = decoy.model_copy(update={
        "kind": "seasonal", "timezone": zone, "period_end": starts[-1], "ai_used": True,
        "context": {**context, "seasonal_months": {"legacy_history": "kept"}},
    })
    db.reports = Mock()
    refreshed = ensure_seasonal_overview(db, old, force=True)
    db.reports.replace_context.assert_called_once_with(old, refreshed)
    assert refreshed.context["gas"]["volume_m3"] == 5
    assert refreshed.context["gas"]["status"] == "partial"
    assert refreshed.context["gas"]["cost"]["status"] == "partial"
    assert refreshed.context["gas"]["cost"]["amounts"] == [{"currency": "RUB", "amount": "0"}]
    assert refreshed.context["gas"]["observed_days"] == 61
    assert refreshed.context["gas"]["ai_stale"] and refreshed.context["gas_interpretation_stale"]
    assert refreshed.summary == old.summary
    assert refreshed.context["seasonal_months"] == {"legacy_history": "kept"}
    missing = refreshed.context["seasonal_overview"]["months"][0]
    assert (missing["gas_source"], missing["gas_volume_m3"], missing["gas_cost"]) == (
        "missing_monthly_report", None, None,
    )
    assert ensure_seasonal_overview(db, refreshed, force=True) is refreshed
    db.reports.replace_context.assert_called_once()


@pytest.mark.ydb
def test_aggregates_known_totals_weighted_means_and_denominator_rates(tmp_path: Path) -> None:
    db = _db(tmp_path)
    start = datetime(2026, 3, 1, tzinfo=UTC)
    for offset, values in enumerate(((2, -4, 0.25, 100), (3, 2, 0.75, 300))):
        left = start + timedelta(days=offset)
        _save(db, _daily(left, left + timedelta(days=1), count=values[0], outdoor=values[1],
                         ratio=values[2], denominator=values[3]))

    report = aggregate_long_period(db, _period(start, start + timedelta(days=2)))

    metrics = {item.name: item for item in report.metrics}
    assert metrics["dhw_episode_count"].value == 5
    assert metrics["dhw_episode_count"].context["aggregation"] == "sum_of_known_daily_values"
    assert metrics["outdoor_mean_temperature_c"].value == -1
    evidence = {item["name"]: item for item in report.context["temporal_evidence"]["metrics"]}
    assert evidence["burner_runtime_request_ratio"]["value"] == pytest.approx(0.625)
    assert evidence["burner_runtime_request_ratio"]["denominator"] == 400
    daily = report.context["long_period_aggregation"]["daily_statistics"]
    assert daily["burner_cycle_median_seconds"]["median_of_daily_values"] == 302.5
    assert "not a seasonal sample quantile" in daily["burner_cycle_median_seconds"]["scope"]
    assert report.events[0].kind == "period_event_summary"
    assert report.events[0].details["original_kind"] == "dhw_reheat_episode"
    assert report.events[0].details["count"] == 2
    assert "DAILY AI TEXT" not in report.summary
    assert report.recommendations == []
    assert report.ai_used is False


@pytest.mark.ydb
def test_missing_days_reduce_coverage_without_adding_fake_zero(tmp_path: Path) -> None:
    db = _db(tmp_path)
    start = datetime(2026, 4, 1, tzinfo=UTC)
    _save(db, _daily(start, start + timedelta(days=1), count=4, outdoor=8, ratio=0.5, denominator=100))

    report = aggregate_long_period(db, _period(start, start + timedelta(days=3)))

    aggregation = report.context["long_period_aggregation"]
    assert aggregation["expected_days"] == 3
    assert aggregation["included_days"] == 1
    assert aggregation["missing_dates"] == ["2026-04-02", "2026-04-03"]
    assert {item.name: item.value for item in report.metrics}["dhw_episode_count"] == 4
    assert report.quality.coverage_pct == pytest.approx(80 / 3, abs=0.01)
    assert "missing_daily_reports" in report.quality.flags


@pytest.mark.ydb
def test_expected_duration_uses_real_dst_local_days_and_windows_are_bounded(tmp_path: Path) -> None:
    db = _db(tmp_path)
    start = datetime(2026, 3, 1, 5, tzinfo=UTC)
    end = datetime(2026, 3, 21, 4, tzinfo=UTC)
    period = _period(start, end, timezone="America/New_York")
    day = start
    for index in range(20):
        next_day = day + timedelta(days=1)
        if index == 7:  # 2026-03-08 is the 23-hour spring-forward day.
            next_day -= timedelta(hours=1)
        _save(db, _daily(day, next_day, count=1, outdoor=index, ratio=0.5, denominator=100))
        day = next_day

    report = aggregate_long_period(db, period)

    aggregation = report.context["long_period_aggregation"]
    assert aggregation["expected_days"] == 20
    assert aggregation["expected_duration_seconds"] == 20 * 86400 - 3600
    assert len(report.context["temporal_evidence"]["windows"]) == 12


@pytest.mark.ydb
def test_empty_period_is_explicit_and_contains_no_synthetic_metrics(tmp_path: Path) -> None:
    db = _db(tmp_path)
    start = datetime(2026, 5, 1, tzinfo=UTC)

    report = aggregate_long_period(db, _period(start, start + timedelta(days=2)))

    assert report.metrics == []
    assert report.events == []
    assert report.quality.score == 0
    assert report.quality.coverage_pct == 0
    assert report.quality.sample_count == 0
    assert report.context["long_period_aggregation"]["missing_dates"] == ["2026-05-01", "2026-05-02"]
    assert report.context["latest_daily_context"]["source_report_id"] is None
    assert "no_completed_daily_reports" in report.quality.flags


@pytest.mark.ydb
def test_long_period_target_is_duration_weighted_and_unknown_without_coverage(tmp_path: Path) -> None:
    db = _db(tmp_path)
    start = datetime(2026, 6, 1, tzinfo=UTC)
    _save(
        db,
        _daily(start, start + timedelta(days=1), count=1, outdoor=10, ratio=0.5, denominator=100, target=20, quality=1),
    )
    _save(db, _daily(start + timedelta(days=1), start + timedelta(days=2), count=1, outdoor=10, ratio=0.5,
                     denominator=100, target=24, quality=.25))

    report = aggregate_long_period(db, _period(start, start + timedelta(days=2)))

    assert report.context["period_target_mean_c"] == 20.8
    assert report.context["target_aggregation"]["covered_duration_seconds"] == 1.25 * 86400
    assert report.context["period_target_coverage_pct"] == 62.5
    empty = aggregate_long_period(_db(tmp_path / "empty"), _period(start, start + timedelta(days=2)))
    assert empty.context["period_target_mean_c"] is None


@pytest.mark.ydb
def test_enriched_legacy_target_means_count_only_observed_days(tmp_path: Path) -> None:
    db = _db(tmp_path)
    start = datetime(2026, 6, 1, tzinfo=UTC)
    first = _daily(start, start + timedelta(days=1), count=1, outdoor=10, ratio=.5, denominator=100)
    first.context.update(period_target_mean_c=20, period_target_coverage_pct=50, current_target_c=30)
    second = _daily(start + timedelta(days=1), start + timedelta(days=2), count=1, outdoor=10,
                    ratio=.5, denominator=100)
    second.context['current_target_c'] = 30
    _save(db, first)
    _save(db, second)
    result = aggregate_long_period(db, _period(start, start + timedelta(days=3)))
    assert result.context['period_target_mean_c'] == 20
    assert result.context['period_target_coverage_pct'] == pytest.approx(16.67)


@pytest.mark.ydb
def test_season_longer_than_31_days_keeps_historical_control_versions_and_uncertain_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import zont_analyzer.adapters.ydb.telemetry as telemetry
    from tests.ydb_support import seed_samples
    from zont_analyzer.application.analysis import AnalysisService
    from zont_analyzer.config import AppConfig
    from zont_analyzer.domain import TelemetryPoint

    db = _db(tmp_path)
    start = datetime(2026, 5, 1, tzinfo=UTC)
    end = start + timedelta(days=40)
    clock = [start - timedelta(days=1)]

    class Clock:
        @classmethod
        def now(cls, timezone):
            return clock[0]

    monkeypatch.setattr(telemetry, "datetime", Clock)
    for days, coefficient in [(-1, 1), (10, 3)]:
        clock[0] = start + timedelta(days=days)
        db.telemetry.save_devices([{"id": "fixture", "raw": {"z3k_config": {"heating_circuits": [
            {"id": 1, "type": 3, "setting_register": 1, "pza": 0, "pid_prop_koef": coefficient},
            {"id": 2, "type": 3, "setting_register": 1, "pza": 0, "pid_prop_koef": 9},
        ]}}}])
    monkeypatch.setattr(telemetry, "datetime", datetime)
    seed_samples(db, [TelemetryPoint(
        device_id="fixture", source_type="z3k_heating_circuit", entity_id="circuit:1", metric_key="target_temp",
        timestamp_utc=start + timedelta(hours=1), value_num=21,
    )], {"circuit:1": "target_temperature"})
    original_history = db.control_settings_history
    reads = []

    def history(device, circuit, left, right):
        reads.append((device, circuit, left, right))
        return original_history(device, circuit, left, right)

    monkeypatch.setattr(db, "control_settings_history", history)
    config = AppConfig()
    config.home.timezone = "UTC"
    report = AnalysisService(db, config).analyze_period(_period(start, end), use_ai=False)
    assert "long_period_aggregation" in report.context
    history = report.context["control_settings_history"]
    assert history["device_id"] == "fixture" and history["circuit_id"] == "1"
    versions = history["versions"]
    assert [item["state"]["fields"]["pid_prop_koef"]["value"] for item in versions] == [1, 3]
    assert versions[1]["boundary"] == {
        "after": int((start - timedelta(days=1)).timestamp() * 1_000_000),
        "no_later_than": int((start + timedelta(days=10)).timestamp() * 1_000_000),
        "exact_effective_at": None,
    }
    current = {item["field"]: item["value"] for item in report.context["control_settings"]["parameters"]}
    assert current["pid_prop_koef"] == 3
    assert reads.count(("fixture", "1", start, end)) == 1
    assert not report.ai_used
