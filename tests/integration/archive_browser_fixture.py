"""Create a deliberately sparse, complete archive for the browser E2E test."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from zont_analyzer.application.owner_context import OwnerContextStore
from zont_analyzer.application.publication import publish_reports
from zont_analyzer.domain import Hypothesis, MetricValue, ObservedPattern, QualityResult, TimeInterval, Unknown
from zont_analyzer.reports import render_html, render_text
from zont_analyzer.runtime import build_runtime

runtime = build_runtime(Path("/config/config.yaml"), Path("/data"))
# Keep one deliberately synthetic installation available to the equipment API.
runtime.db.save_devices([{
    "device_id": "browser-synthetic-device",
    "name": "Browser synthetic boiler",
    "model": "FutureModel XSS-safe",
    "_equipment": {
        "coordinates": {"value": {"latitude": 48.25, "longitude": 12.5}, "source": "fixture:loc"},
        "boiler_model": {"value": "FutureModel XSS-safe", "source": "fixture:adapter"},
    },
}])
OwnerContextStore(runtime.db).update_profile("browser-synthetic-device", {
    "fields": {"installation_notes": {"value": "<b>synthetic owner note</b>"}},
})
analysis = runtime.analysis(no_ai=True)


def save_with_gas(report, gas: dict) -> None:
    report.context["gas"] = gas
    runtime.db.save_report(report, render_text(report))

# The gaps are intentional: navigation must skip 2 and 4 August.
for selected in (date(2026, 8, 1), date(2026, 8, 3), date(2026, 8, 5)):
    report = analysis.analyze_daily(selected, use_ai=False)
    report.metrics.append(MetricValue(
        id=f"band:{selected}", name="time_in_target_band_pct", value=100, unit="%",
    ))
    report.hypotheses = [Hypothesis(
        id="h:browser", statement="Синтетическая гипотеза <unsafe>", confidence=.4,
        confidence_basis="Нет прямого сигнала", rationale="Только косвенные признаки",
        interval=TimeInterval(started_at=report.period_start, ended_at=report.period_end, timezone=report.timezone),
        alternatives=["Автоматика"], evidence_for=[{"id": "unconfirmed:browser"}],
    )]
    status = {1: "unknown", 3: "measured", 5: "estimated"}[selected.day]
    gas = {"status": status, "volume_m3": None if status == "unknown" else 12.3,
           "lower_m3": 10, "upper_m3": 15, "reliability_index_pct": 72,
           "coverage_pct": 88, "model_version": "gas-browser-1", "observed_days": 1,
           "model": {"validation_relative_error": .12, "heldout_interval_count": 3},
           "observed_hours": 20, "flame_hours": 4, "flame_pct": 20,
           "scope": "boiler", "reasons": ["неполный интервал"], "complete": False,
           "ai_stale": selected.day == 5}
    save_with_gas(report, gas)
for week in (27, 29, 31):
    save_with_gas(analysis.analyze_week(2026, week, use_ai=False), {
        "status": "measured", "volume_m3": 80, "coverage_pct": 100,
        "reliability_index_pct": 80, "observed_days": 7, "complete": True,
    })
for month in (4, 6, 7):
    save_with_gas(analysis.analyze_month(2026, month, use_ai=False), {
        "status": "extrapolated", "volume_m3": 300, "lower_m3": 250, "upper_m3": 380,
        "coverage_pct": 60, "reliability_index_pct": 45, "observed_days": 18,
        "complete": True,
    })
for year, season in ((2025, "autumn"), (2026, "spring"), (2026, "autumn")):
    save_with_gas(analysis.analyze_season(year, season, use_ai=False), {
        "status": "estimated", "volume_m3": 900, "lower_m3": 700, "upper_m3": 1300,
        "coverage_pct": 55, "reliability_index_pct": 35, "observed_days": 45,
        "complete": False, "reasons": ["сезон наблюдался не полностью"],
    })

# Rendering fixtures deliberately exercise gas UI states independently of model tests.
with patch("zont_analyzer.application.gas.GasService.refresh", lambda self, report: report):
    # Fixture preparation drains the same bounded queue used by normal cycles.
    for _ in range(3):
        result = publish_reports(runtime)
        if not result["pending_reports"]:
            break
    assert result["pending_reports"] == 0
# Three sparse weeks also expose the heating page explaining the gaps.
assert result["reports"] == 13

# Render large values through the real template, without changing stored reports.
layout_report = report.model_copy(deep=True)
layout_report.context["gas"] = {
    "status": "measured", "scope": "whole_meter", "volume_m3": 9999.99,
    "reliability_index_pct": 35,
    "cost": {"status": "available", "amounts": [{"currency": "RUB", "amount": "99999.99"}]},
    "purpose_split": {
        "status": "estimated", "total_modelled_m3": 9999.99, "unallocated_m3": 0,
        "components": {
            "heating": {"volume_m3": 9000}, "dhw": {"volume_m3": 900},
            "purpose_unknown": {"volume_m3": 99.99},
        },
    },
}
Path("/publish/gas-layout.html").write_text(render_html(layout_report))

# Cross-season comparisons must be readable before engineering details, including on mobile.
season_report = report.model_copy(deep=True)
season_report.kind = "seasonal"
season_report.period_start = datetime(2026, 9, 1, tzinfo=UTC)
season_report.period_end = datetime(2026, 11, 1, tzinfo=UTC)
season_report.quality = QualityResult(
    score=.9, coverage_pct=99, max_gap_seconds=60, stuck_pct=0, implausible_jumps=0, sample_count=100,
)
season_report.metrics = [MetricValue(id="room", name="mean_temperature_c", value=22.3, unit="°C")]
season_report.ai_used = True
season_report.summary = ("Синтетический вывод ИИ за сезон. Осень стала теплее, но смена источника "
                         "ограничивает сравнение средней температуры дома.")
season_cost = {"status": "available", "amounts": [{"currency": "RUB", "amount": "233.01"}]}
season_report.context["gas"] = {
    "algorithm_version": "gas-season-monthly-v1", "status": "estimated", "scope": "boiler",
    "volume_m3": 22.9, "cost": season_cost,
    "purpose_split": {
        "status": "estimated", "total_modelled_m3": 22.9, "unallocated_m3": 0,
        "components": {"heating": {"volume_m3": 16.4}, "dhw": {"volume_m3": 6.2},
                       "purpose_unknown": {"volume_m3": .3}},
    },
}
season_days = {
    date(2026, 9, 1): {"room_c": 22.0, "room_segment": 0, "outdoor_c": 11.0, "outdoor_segment": 0},
    date(2026, 9, 2): {"room_c": 22.3, "room_segment": 0, "target_c": 21.0, "target_segment": 0},
    date(2026, 9, 4): {"room_c": 21.1, "room_segment": 0},
    date(2026, 9, 5): {"room_c": 19.9, "room_segment": 1},
    date(2026, 10, 2): {"outdoor_c": 5.2, "outdoor_segment": 0},
}
season_dates = [date(2026, 9, 1) + timedelta(days=offset) for offset in range(61)]
season_report.context["seasonal_overview"] = {
    "timezone": "UTC", "expected_days": 61, "included_days": 5,
    "days": [{"day": day.isoformat(), "included": day in season_days, **season_days.get(day, {})}
             for day in season_dates],
    "months": [
        {"month": "2026-09", "expected_days": 30, "included_days": 4, "room_mixed_sources": True,
         "outdoor_c": 11, "outdoor_coverage_pct": 22, "gas_volume_m3": 22.9, "gas_cost": season_cost},
        {"month": "2026-10", "expected_days": 31, "included_days": 1, "outdoor_c": 5.2,
         "heating_flame_hours": 4.1, "heating_days": 1},
    ],
}
interval = TimeInterval(started_at=season_report.period_start, ended_at=season_report.period_end,
                        timezone=season_report.timezone)
season_report.observed_patterns = [ObservedPattern(
    id="pattern:season", statement="Синтетическое наблюдение: в комнате стало теплее.", interval=interval,
    epistemic_level="derived",
)]
season_report.unknowns = [Unknown(id="unknown:season", statement="Синтетическое ограничение.", interval=interval)]
season_report.context["period_comparisons"] = [{
    "label": "Прошлая осень", "selection": "Сравнение выбранных суток, не итог всего сезона.",
    "matched_windows": [{
        "before_start": "2025-10-01T00:00:00+00:00", "before_end": "2025-10-02T00:00:00+00:00",
        "after_start": "2026-10-01T00:00:00+00:00", "after_end": "2026-10-02T00:00:00+00:00",
        "status": "limited", "confounders": ["weather_not_comparable"],
        "metrics": [{"name": "room_mean_c", "unit": "celsius", "before": 21.2,
                     "after": 22.3, "absolute_change": 1.1, "relative_change_pct": 5.19}],
    }],
}]
Path("/publish/season-comparison.html").write_text(render_html(season_report))

# A standalone manual experiment must remain available with no advice cards.
owner_experiment_report = report.model_copy(deep=True)
owner_experiment_report.recommendations = []
Path("/publish/owner-experiment.html").write_text(render_html(owner_experiment_report))
