from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.ydb_support import make_database
from zont_analyzer.adapters.ydb.application import Database
from zont_analyzer.adapters.ydb.publication import PublicationRepository
from zont_analyzer.adapters.ydb.telemetry import bump_revision
from zont_analyzer.application import publication
from zont_analyzer.application.gas import GasService
from zont_analyzer.config import AppConfig, LoadedConfig, Secrets
from zont_analyzer.runtime import Runtime


def _runtime(tmp_path: Path):
    loaded = LoadedConfig(config=AppConfig(), secrets=Secrets(), config_path=None,
                          data_dir=tmp_path, sources={})
    return Runtime(loaded, make_database(tmp_path))


def _daily_reports(runtime, count: int, *, start: date = date(2026, 8, 1)):
    analysis = runtime.analysis(no_ai=True)
    return [analysis.analyze_daily(start + timedelta(days=day), use_ai=False) for day in range(count)]


def _record_change(db, scope: str, identifier: str, payload: dict | None = None) -> None:
    def write(tx) -> None:
        revision = bump_revision(tx, "publication")
        tx.execute(
            "DECLARE $scope AS Utf8; DECLARE $identifier AS Utf8; DECLARE $revision AS Int64; "
            "DECLARE $payload AS Utf8; "
            "UPSERT INTO publication_changes (scope,identifier,revision,payload) "
            "VALUES ($scope,$identifier,$revision,$payload);",
            {"$scope": scope, "$identifier": identifier, "$revision": revision,
             "$payload": json.dumps(payload or {})},
        )

    db.storage.transaction(write)


@pytest.mark.ydb
def test_queue_events_survive_drain_and_count_transient_enqueue_render_cycles(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    reports = _daily_reports(runtime, 4)
    first = publication.publish_reports(runtime, batch_size=1)
    assert first["queue_metrics"]["added"] == 4
    assert first["queue_metrics"]["completed"] == 1
    assert first["queue_metrics"]["requeued"] == 0
    started = first["queue_metrics"]["started_timestamp_seconds"]
    drained = publication.publish_reports(runtime, batch_size=8)
    assert drained["queue_metrics"] == {"started_timestamp_seconds": started, "added": 4,
                                         "completed": 4, "requeued": 0}
    _record_change(runtime.db, "render", reports[0].id)
    same_batch = publication.publish_reports(runtime)
    assert same_batch["pending_reports"] == 0
    assert same_batch["queue_metrics"] == {"started_timestamp_seconds": started, "added": 4,
                                            "completed": 5, "requeued": 1}
    state = PublicationRepository(runtime.db.storage).load_meta()["queue_metrics"]
    assert publication.publish_reports(runtime)["queue_metrics"] == same_batch["queue_metrics"]
    assert PublicationRepository(runtime.db.storage).load_meta()["queue_metrics"] == state


@pytest.mark.ydb
def test_tracking_activation_does_not_invent_historical_additions(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    _daily_reports(runtime, 3)
    publication.publish_reports(runtime, batch_size=1)
    runtime.db.storage.execute("DELETE FROM metadata WHERE name='publication:queue_metrics';")
    resumed = publication.publish_reports(runtime, batch_size=1)
    assert resumed["queue_metrics"]["added"] == 0
    assert resumed["queue_metrics"]["completed"] == 1
    assert resumed["queue_metrics"]["requeued"] == 0
    assert resumed["queue_metrics"]["started_timestamp_seconds"] > 0


@pytest.mark.ydb
def test_failed_render_does_not_commit_queue_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _runtime(tmp_path)
    _daily_reports(runtime, 1)
    original = publication.render_html

    def failed_render(*args, **kwargs):
        raise RuntimeError("render")

    monkeypatch.setattr(publication, "render_html", failed_render)
    with pytest.raises(RuntimeError, match="render"):
        publication.publish_reports(runtime)
    assert "queue_metrics" not in PublicationRepository(runtime.db.storage).load_meta()
    monkeypatch.setattr(publication, "render_html", original)
    retried = publication.publish_reports(runtime)
    assert retried["queue_metrics"]["added"] == retried["queue_metrics"]["completed"] == 1


@pytest.mark.ydb
def test_committed_metrics_recover_when_publisher_loses_its_result(tmp_path: Path, monkeypatch) -> None:
    runtime = _runtime(tmp_path)
    _daily_reports(runtime, 1)
    original = PublicationRepository.save

    def lost_result(*args, **kwargs):
        assert original(*args, **kwargs)
        raise RuntimeError("publisher result lost")

    with monkeypatch.context() as patch:
        patch.setattr(PublicationRepository, "save", lost_result)
        with pytest.raises(RuntimeError, match="publisher result lost"):
            publication.publish_reports(runtime)
    recovered = publication.publish_reports(runtime)
    assert recovered["rendered_reports"] == 0
    assert recovered["queue_metrics"]["added"] == recovered["queue_metrics"]["completed"] == 1


@pytest.mark.ydb
def test_damaged_metrics_start_new_epoch_without_blocking_publication(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    report = _daily_reports(runtime, 1)[0]
    first = publication.publish_reports(runtime)["queue_metrics"]
    runtime.db.storage.execute(
        "UPSERT INTO metadata(name,value) VALUES ('publication:queue_metrics','invalid-json');",
    )
    _record_change(runtime.db, "render", report.id)
    repaired = publication.publish_reports(runtime)["queue_metrics"]
    assert repaired["started_timestamp_seconds"] > first["started_timestamp_seconds"]
    assert repaired["added"] == 0
    assert repaired["completed"] == repaired["requeued"] == 1


@pytest.mark.ydb
def test_noop_does_not_recalculate_or_walk_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _runtime(tmp_path)
    _daily_reports(runtime, 1)
    publication.publish_reports(runtime)

    monkeypatch.setattr(GasService, "refresh", lambda *args: pytest.fail("refresh on no-op"))
    monkeypatch.setattr(publication, "render_html", lambda *args, **kwargs: pytest.fail("render on no-op"))
    monkeypatch.setattr(PublicationRepository, "load",
                        lambda *args, **kwargs: pytest.fail("full index load on no-op"))
    monkeypatch.setattr(PublicationRepository, "canonical_reports",
                        lambda *args, **kwargs: pytest.fail("canonical report walk on no-op"))

    result = publication.publish_reports(runtime)
    assert result["rendered_reports"] == 0
    assert result["pending_reports"] == 0


@pytest.mark.ydb
@pytest.mark.parametrize("view", ["gas_validation", "renderers"])
def test_view_update_republishes_in_batches_without_calibration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: str,
) -> None:
    from zont_analyzer.application import regulation_refresh
    from zont_analyzer.reports import gas_validation, renderers

    runtime = _runtime(tmp_path)
    reports = _daily_reports(runtime, 3)
    publication.publish_reports(runtime)
    before = {report.id: runtime.db.report(report.id).model_dump_json() for report in reports}
    monkeypatch.setattr({"gas_validation": gas_validation, "renderers": renderers}[view],
                        "VIEW_VERSION", "test-view-update")
    monkeypatch.setattr(GasService, "refresh", lambda *args: pytest.fail("view update recalibrated gas"))
    monkeypatch.setattr(GasService, "refresh_cost", lambda *args: pytest.fail("view update recalculated cost"))
    monkeypatch.setattr(regulation_refresh, "_build_context",
                        lambda *args: pytest.fail("view update read regulation history"))

    results = [publication.publish_reports(runtime, batch_size=1) for _ in range(3)]

    assert [result["rendered_reports"] for result in results] == [1, 1, 1]
    assert [result["pending_reports"] for result in results] == [2, 1, 0]
    assert {report.id: runtime.db.report(report.id).model_dump_json() for report in reports} == before
    assert publication.publish_reports(runtime)["rendered_reports"] == 0


@pytest.mark.ydb
def test_changed_stored_report_renders_saved_gas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _runtime(tmp_path)
    report = _daily_reports(runtime, 2)
    publication.publish_reports(runtime)
    changed = report[0].model_copy(update={
        "summary": "changed", "generated_at": report[0].generated_at + timedelta(seconds=1),
    })
    runtime.db.save_report(changed, "changed")

    monkeypatch.setattr(GasService, "__init__", lambda *args: pytest.fail("publication recalculated gas"))
    result = publication.publish_reports(runtime)
    assert result["rendered_reports"] == 1
    _, export = publication.archive_paths(Path(result["manifest"]).parent, changed)
    assert json.loads(export.read_text())["context"]["gas"] == changed.context["gas"]


@pytest.mark.ydb
def test_changed_published_report_gets_slot_before_old_backlog(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    reports = _daily_reports(runtime, 5)
    publication.publish_reports(runtime, batch_size=100)
    _record_change(runtime.db, "global", "render")
    changed = reports[-2].model_copy(update={
        "summary": "updated canonical report",
        "generated_at": reports[-2].generated_at + timedelta(seconds=1),
    })
    runtime.db.save_report(changed, "changed")
    first = publication.publish_reports(runtime, batch_size=1)
    assert first["rendered_reports"] == 1
    assert first["latest_report_id"] == reports[-1].id
    result = publication.publish_reports(runtime, batch_size=1)

    output = Path(result["manifest"]).parent
    assert result["rendered_reports"] == 1
    assert json.loads(publication.archive_paths(output, changed)[1].read_text())["summary"] == (
        "updated canonical report"
    )
    assert result["pending_reports"] > 0


@pytest.mark.ydb
def test_legacy_seasonal_overview_is_saved_once_and_view_refresh_is_selective(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from zont_analyzer.application import incremental_publication, seasonal_overview
    from zont_analyzer.application.pilot import reports_directory
    from zont_analyzer.domain import QualityResult, Report
    from zont_analyzer.reports import chart_data

    runtime = _runtime(tmp_path)
    daily = _daily_reports(runtime, 2)
    start = datetime(2024, 9, 1, tzinfo=UTC)
    end = datetime(2024, 12, 1, tzinfo=UTC)
    seasonal = Report(
        id="seasonal:legacy-autumn", kind="seasonal", period_start=start, period_end=end,
        generated_at=end + timedelta(hours=1), timezone="UTC", context={},
        quality=QualityResult(score=0, coverage_pct=0, max_gap_seconds=0, stuck_pct=0,
                              implausible_jumps=0, sample_count=0),
        summary="saved legacy season",
    )
    runtime.db.save_report(seasonal, "legacy")
    publication.publish_reports(runtime, batch_size=100)
    # Simulate the selective overview-version migration on an existing archive.
    runtime.db.storage.execute("DELETE FROM metadata WHERE name='publication:seasonal_overview_view';")
    runtime.db.reports.replace_context(
        runtime.db.report(seasonal.id),
        runtime.db.report(seasonal.id).model_copy(update={"context": {}}),
    )
    original = runtime.db.report(seasonal.id)
    cached_packet = {
        "timezone": "UTC", "gap_policy": "explicit",
        "series": {"control_temperature": {"label": "room", "unit": "°C", "points": []}},
    }
    assert chart_data._store_chart_cache(runtime.db, original, cached_packet)

    calls = 0
    dependent_calls = 0
    original_build = seasonal_overview.build_seasonal_report_context
    original_dependents = incremental_publication._dependents

    def count_build(db, period):
        nonlocal calls
        calls += 1
        return original_build(db, period)

    def track_dependents(items, report, now, *, db):
        nonlocal dependent_calls
        dependent_calls += 1
        return original_dependents(items, report, now, db=db)

    monkeypatch.setattr(seasonal_overview, "build_seasonal_report_context", count_build)
    monkeypatch.setattr(incremental_publication, "_dependents", track_dependents)
    monkeypatch.setattr(chart_data, "build_chart_data",
                        lambda *args: pytest.fail("legacy enrichment reread raw seasonal telemetry"))
    result = publication.publish_reports(runtime, batch_size=1)
    output = reports_directory(runtime)
    saved = runtime.db.report(seasonal.id)
    assert result["rendered_reports"] == 1
    assert result["pending_reports"] == 0
    assert calls == 1
    assert dependent_calls == 0
    assert saved.context["seasonal_overview"]["algorithm_version"] == "seasonal-overview-v2"
    assert saved.generated_at == seasonal.generated_at and saved.summary == seasonal.summary
    assert "2024-09-01" in publication.archive_paths(output, saved)[0].read_text()
    assert json.loads(publication.archive_paths(output, saved)[1].read_text())["context"][
        "seasonal_overview"]["expected_days"] == 91
    assert all(runtime.db.report(report.id).context.get("seasonal_overview") is None for report in daily)

    monkeypatch.setattr(seasonal_overview, "build_seasonal_report_context",
                        lambda *args: pytest.fail("idle publication reread daily reports"))
    assert publication.publish_reports(runtime)["rendered_reports"] == 0


@pytest.mark.ydb
def test_local_direct_publish_enriches_legacy_season_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    from zont_analyzer.application import seasonal_overview
    from zont_analyzer.application.pilot import reports_directory
    from zont_analyzer.domain import QualityResult, Report

    runtime = _runtime(tmp_path)
    start = datetime(2024, 9, 1, tzinfo=UTC)
    end = datetime(2024, 12, 1, tzinfo=UTC)
    report = Report(
        id="seasonal:local-direct-legacy", kind="seasonal", period_start=start, period_end=end,
        generated_at=end + timedelta(hours=1), timezone="UTC", context={},
        quality=QualityResult(score=0, coverage_pct=0, max_gap_seconds=0, stuck_pct=0,
                              implausible_jumps=0, sample_count=0),
        summary="legacy local direct report",
    )
    runtime.db.save_report(report, "legacy")
    calls = 0
    original_build = seasonal_overview.build_seasonal_report_context

    def count_build(db, period):
        nonlocal calls
        calls += 1
        return original_build(db, period)

    monkeypatch.setattr(seasonal_overview, "build_seasonal_report_context", count_build)
    publication.publish_report(runtime, report.id)
    output = reports_directory(runtime)
    saved = runtime.db.report(report.id)
    assert calls == 1
    assert saved.context["seasonal_overview"]["expected_days"] == 91
    assert json.loads(publication.archive_paths(output, saved)[1].read_text())["context"][
        "seasonal_overview"]["algorithm_version"] == "seasonal-overview-v2"

    monkeypatch.setattr(seasonal_overview, "build_seasonal_report_context",
                        lambda *args: pytest.fail("direct republish rebuilt saved seasonal overview"))
    publication.publish_report(runtime, report.id)
    assert calls == 1


@pytest.mark.ydb
def test_monthly_gas_cost_change_refreshes_seasonal_canonical_without_archive_fanout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from zont_analyzer.application.seasonal_overview import build_seasonal_report_context
    from zont_analyzer.domain import QualityResult, Report
    from zont_analyzer.domain.periods import Period

    runtime = _runtime(tmp_path)
    starts = [datetime(2024, month, 1, tzinfo=UTC) for month in (9, 10, 11)]
    ends = [datetime(2024, month, 1, tzinfo=UTC) for month in (10, 11, 12)]
    monthly: list[Report] = []
    for start, end, volume, cost in zip(starts, ends, (10, 20, 30), (100, 200, 300), strict=True):
        days = (end - start).days
        monthly.append(Report(
            id=f"report:monthly:{int(start.timestamp())}:report-v2", kind="monthly",
            period_start=start, period_end=end, generated_at=end + timedelta(hours=1),
            timezone="UTC", summary="monthly canonical", quality=QualityResult(
                score=0.9, coverage_pct=100, max_gap_seconds=0, stuck_pct=0,
                implausible_jumps=0, sample_count=10,
            ),
            context={"gas": {
                "algorithm_version": "gas-season-monthly-v1", "status": "estimated",
                "scope": "boiler", "volume_m3": volume, "lower_m3": volume - 1,
                "upper_m3": volume + 1, "coverage_pct": 100,
                "cost": {"status": "available", "amounts": [
                    {"currency": "RUB", "amount": str(cost)},
                ], "coverage_pct": 100},
                "aggregation": {"available_days": days},
            }},
        ))
    for report in monthly:
        runtime.db.save_report(report, "monthly")
    season_period = Period(
        kind="seasonal", start=starts[0], end=ends[-1], observed_end=ends[-1],
        timezone="UTC", complete=True,
    )
    facts = build_seasonal_report_context(runtime.db, season_period)
    seasonal = Report(
        id="seasonal:canonical-month-dependency", kind="seasonal",
        period_start=starts[0], period_end=ends[-1], generated_at=ends[-1] + timedelta(hours=1),
        timezone="UTC", context={**facts, "ai_provenance": {"model": "synthetic-model"}},
        quality=QualityResult(score=0.9, coverage_pct=100, max_gap_seconds=0, stuck_pct=0,
                              implausible_jumps=0, sample_count=30),
        summary="saved seasonal analysis", ai_used=True,
    )
    runtime.db.save_report(seasonal, "seasonal")
    publication.publish_reports(runtime, batch_size=100)
    before_ai = runtime.db.report(seasonal.id)
    assert before_ai.context["seasonal_overview"]["months"][0]["gas_volume_m3"] == 10
    assert before_ai.context["gas"]["cost"]["amounts"][0]["amount"] == "600"

    ai_only = runtime.db.report(monthly[0].id).model_copy(update={
        "summary": "monthly AI narrative changed",
        "generated_at": monthly[0].generated_at + timedelta(seconds=1),
        "ai_used": True,
        "context": {**monthly[0].context, "ai_provenance": {"model": "synthetic-monthly-model"}},
    })
    runtime.db.save_report(ai_only, "monthly AI-only change")
    ai_only_result = publication.publish_reports(runtime, batch_size=8)
    assert ai_only_result["rendered_reports"] == 1
    assert ai_only_result["pending_reports"] == 0
    assert runtime.db.report(seasonal.id).context["seasonal_overview"] == (
        before_ai.context["seasonal_overview"]
    )

    changed = runtime.db.report(monthly[0].id).model_copy(deep=True)
    changed.context["gas"]["volume_m3"] = 12
    changed.context["gas"]["lower_m3"] = 11
    changed.context["gas"]["upper_m3"] = 13
    changed.context["gas"]["cost"]["amounts"][0]["amount"] = "125"
    changed.generated_at += timedelta(seconds=1)
    runtime.db.save_report(changed, "monthly gas and price changed")

    monkeypatch.setattr(GasService, "__init__",
                        lambda *args: pytest.fail("monthly gas dependency recalculated the model"))
    monkeypatch.setattr("zont_analyzer.application.incremental_publication._dependents",
                        lambda *args, **kwargs: pytest.fail("monthly report fanned out regulation work"))
    result = publication.publish_reports(runtime, batch_size=8)

    output = Path(result["manifest"]).parent
    refreshed = runtime.db.report(seasonal.id)
    september = next(row for row in refreshed.context["seasonal_overview"]["months"]
                     if row["month"] == "2024-09")
    assert result["rendered_reports"] == 2
    assert result["pending_reports"] == 0
    assert september["gas_source"] == "monthly_report"
    assert september["gas_volume_m3"] == 12
    assert september["gas_cost"]["amounts"][0]["amount"] == "125"
    assert refreshed.context["gas"]["cost"]["amounts"][0]["amount"] == "625"
    assert refreshed.context["gas_interpretation_stale"] is True
    assert refreshed.context["gas"]["ai_stale"] is True
    assert refreshed.context["ai_provenance"] == before_ai.context["ai_provenance"]
    assert refreshed.generated_at == seasonal.generated_at
    exported = json.loads(publication.archive_paths(output, refreshed)[1].read_text())
    assert exported["context"]["seasonal_overview"]["months"][0]["gas_cost"]["amounts"][0][
        "amount"
    ] == "125"
    page = publication.archive_paths(output, refreshed)[0].read_text()
    assert "12,00 м³" in page and "625,00 руб." in page


@pytest.mark.ydb
def test_initial_publish_is_bounded_and_restart_can_drain_with_daily_latest(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    daily = _daily_reports(runtime, 3)
    analysis = runtime.analysis(no_ai=True)
    analysis.analyze_week(2026, 31, use_ai=False)
    first = publication.publish_reports(runtime, batch_size=2)
    assert first["pending_reports"] > 0

    restarted_db = Database(runtime.db.storage.config)
    try:
        restarted = Runtime(runtime.loaded, restarted_db)
        results = [first]
        while results[-1]["pending_reports"]:
            results.append(publication.publish_reports(restarted, batch_size=2))
    finally:
        restarted_db.close()
    assert results[-1]["pending_reports"] == 0
    assert results[-1]["latest_report_id"] == daily[-1].id
    assert sum(item["rendered_reports"] for item in results) >= 4


@pytest.mark.ydb
def test_publication_failure_leaves_pending_work_for_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _runtime(tmp_path)
    _daily_reports(runtime, 1)
    original = publication.render_html
    failed = True

    def fail_once(*args, **kwargs):
        nonlocal failed
        if failed:
            failed = False
            raise OSError("render failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(publication, "render_html", fail_once)
    with pytest.raises(OSError, match="render failed"):
        publication.publish_reports(runtime, batch_size=2)
    result = publication.publish_reports(runtime, batch_size=2)
    assert result["pending_reports"] == 0
    assert result["rendered_reports"] == 1


@pytest.mark.ydb
def test_new_week_is_published_before_old_archive_maintenance(tmp_path: Path) -> None:
    import json

    runtime = _runtime(tmp_path)
    daily = _daily_reports(runtime, 12, start=date(2026, 9, 9))
    publication.publish_reports(runtime, batch_size=100)
    _record_change(runtime.db, "global", "render")
    # Leave an older backlog before the newly completed week enters the queue.
    publication.publish_reports(runtime, batch_size=1)
    weekly = runtime.analysis(no_ai=True).analyze_week(2026, 38, use_ai=False)
    result = publication.publish_reports(runtime, batch_size=2)
    manifest = json.loads(Path(result["manifest"]).read_text())
    assert any(item["href"] == "weekly/2026-09-14.html" for item in manifest["reports"])
    html, exported = publication.archive_paths(Path(result["manifest"]).parent, weekly)
    assert html.is_file() and exported.is_file()
    assert result["rendered_reports"] == 2
    assert result["pending_reports"] > 0
    assert result["latest_report_id"] == daily[-1].id


@pytest.mark.ydb
def test_meter_change_renders_only_affected_days_and_latest(tmp_path: Path, monkeypatch) -> None:
    from zont_analyzer.application.owner_context import OwnerContextStore
    from zont_analyzer.application.pilot import reports_directory

    runtime = _runtime(tmp_path)
    reports = _daily_reports(runtime, 4)
    publication.publish_reports(runtime)
    before = {report.id: runtime.db.report(report.id).context["gas"] for report in reports}
    store = OwnerContextStore(runtime.db)
    checkpoint = runtime.db.source_revision()
    first_day = reports[0].period_start.astimezone(ZoneInfo(reports[0].timezone)).date().isoformat()
    second_day = reports[1].period_start.astimezone(ZoneInfo(reports[1].timezone)).date().isoformat()
    reading = store.update_gas(reports[-1].id, {"day": first_day, "value_m3": "123"})["reading"]
    assert runtime.db.source_revision() > checkpoint

    monkeypatch.setattr(GasService, "__init__", lambda *args: pytest.fail("meter change recalculated gas"))
    monkeypatch.setattr(PublicationRepository, "load", lambda *args: pytest.fail("full archive index load"))
    out = reports_directory(runtime)
    first = publication.publish_reports(runtime, batch_size=1)
    assert first["rendered_reports"] == 1
    assert first["pending_reports"] == 1
    assert '"value_m3":"123"' in (out / "latest.html").read_text()
    assert "Текущее показание: 123 м³" not in publication.archive_paths(out, reports[0])[0].read_text()
    second = publication.publish_reports(runtime, batch_size=1)
    assert second["rendered_reports"] == 1
    assert second["pending_reports"] == 0
    assert "Текущее показание: 123 м³" in publication.archive_paths(out, reports[0])[0].read_text()

    store.update_gas(reports[-1].id, {"day": second_day, "reading_id": reading["id"], "value_m3": "124"})
    moved = publication.publish_reports(runtime)
    assert moved["rendered_reports"] == 3
    assert moved["pending_reports"] == 0
    assert "Показание не задано" in publication.archive_paths(out, reports[0])[0].read_text()
    assert "Текущее показание: 124 м³" in publication.archive_paths(out, reports[1])[0].read_text()
    assert {report.id: runtime.db.report(report.id).context["gas"] for report in reports} == before
    assert publication.publish_reports(runtime)["rendered_reports"] == 0


@pytest.mark.ydb
@pytest.mark.parametrize("drain_before_rebuild", [False, True])
def test_tariff_repricing_survives_rebuild_and_preserves_saved_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drain_before_rebuild: bool,
) -> None:
    from zont_analyzer.application.gas_tariffs import GasTariffStore

    runtime = _runtime(tmp_path)
    reports = _daily_reports(runtime, 2)
    for report in reports:
        report.context["gas"] = {"volume_m3": 2.0, "model_version": "saved"}
        runtime.db.save_report(report, report.summary)
    publication.publish_reports(runtime)
    GasTariffStore(runtime.db, runtime.config.home.effective_timezone).save({
        "price": "8.01", "currency": "RUB", "effective_month": "2026-08",
    })
    monkeypatch.setattr(GasService, "refresh", lambda *args: pytest.fail("gas model recalculated for tariff"))
    monkeypatch.setattr(GasService, "model", lambda *args: pytest.fail("repricing read the gas model"))
    if drain_before_rebuild:
        assert publication.publish_reports(runtime, batch_size=1)["pending_reports"] == 1
    assert publication.publish_reports(runtime, rebuild=True)["rendered_reports"] == 2
    for report in reports:
        gas = runtime.db.report(report.id).context["gas"]
        assert gas["volume_m3"] == 2.0 and gas["model_version"] == "saved"
        assert gas["cost"]["amounts"][0]["amount"] == "16.02"
    assert publication.publish_reports(runtime)["rendered_reports"] == 0


@pytest.mark.ydb
def test_exact_tariff_marker_recalculates_only_affected_period(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    _daily_reports(runtime, 2)
    publication.publish_reports(runtime)
    _record_change(runtime.db, "tariff", "2026-08-02T00:00:00+00:00")
    assert publication.publish_reports(runtime)["rendered_reports"] == 1
    assert publication.publish_reports(runtime)["rendered_reports"] == 0


@pytest.mark.ydb
def test_telemetry_outside_archive_is_idle_and_late_hour_is_targeted(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    reports = _daily_reports(runtime, 3)
    publication.publish_reports(runtime)
    _record_change(runtime.db, "telemetry", "2026-09-13T12")
    assert publication.publish_reports(runtime)["rendered_reports"] == 0
    _record_change(runtime.db, "telemetry", "2026-08-01T12")
    assert publication.publish_reports(runtime)["rendered_reports"] == 1
    assert publication.publish_reports(runtime)["rendered_reports"] == 0
    assert reports[0].id != reports[-1].id


@pytest.mark.ydb
def test_old_calibration_events_and_queue_items_keep_saved_gas(tmp_path: Path, monkeypatch) -> None:
    runtime = _runtime(tmp_path)
    first, second = _daily_reports(runtime, 2)
    publication.publish_reports(runtime)
    before = {report.id: runtime.db.report(report.id).context["gas"] for report in (first, second)}
    repository = PublicationRepository(runtime.db.storage)
    monkeypatch.setattr(GasService, "__init__", lambda *args: pytest.fail("old gas work recalculated gas"))
    monkeypatch.setattr(PublicationRepository, "load", lambda *args: pytest.fail("full archive index load"))

    _record_change(runtime.db, "telemetry-gas", "2026-08-01T12")
    _record_change(runtime.db, "global", "gas")
    assert publication.publish_reports(runtime)["rendered_reports"] == 0
    assert int(repository.load_meta()["checkpoint"]) == runtime.db.source_revision()

    # Old scheduled items contain a render flag together with the gas bit.
    runtime.db.storage.execute("UPDATE publication_items SET dirty=3, queued_at=1 WHERE href>'';")
    assert publication.publish_reports(runtime, batch_size=1)["pending_reports"] == 1
    assert publication.publish_reports(runtime, batch_size=1)["pending_reports"] == 0
    assert {report.id: runtime.db.report(report.id).context["gas"] for report in (first, second)} == before


@pytest.mark.ydb
def test_change_during_publication_remains_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from zont_analyzer.application.owner_context import OwnerContextStore
    from zont_analyzer.application.pilot import reports_directory

    runtime = _runtime(tmp_path)
    report = _daily_reports(runtime, 1)[0]
    original = publication.render_html
    changed = False

    def concurrent_write(*args, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            OwnerContextStore(runtime.db).update_gas(report.id, {"value_m3": "321"})
        return original(*args, **kwargs)

    monkeypatch.setattr(publication, "render_html", concurrent_write)
    publication.publish_reports(runtime)
    assert publication.publish_reports(runtime)["rendered_reports"] == 1
    assert "Текущее показание: 321 м³" in (reports_directory(runtime) / "latest.html").read_text()
    assert publication.publish_reports(runtime)["rendered_reports"] == 0


@pytest.mark.parametrize("damage", ["missing_manifest", "missing_html", "corrupt_json", "missing_latest", "rebuild"])
@pytest.mark.ydb
def test_durable_index_and_artifact_recovery(tmp_path: Path, damage: str, monkeypatch) -> None:
    from zont_analyzer.application.pilot import reports_directory

    runtime = _runtime(tmp_path)
    report = _daily_reports(runtime, 1)[0]
    publication.publish_reports(runtime)
    output = reports_directory(runtime)
    saved_gas = runtime.db.report(report.id).context["gas"]
    monkeypatch.setattr(GasService, "__init__", lambda *args: pytest.fail("recovery recalculated gas"))
    if damage == "missing_manifest":
        (output / "reports.json").unlink()
    elif damage == "missing_html":
        (output / "daily/2026-08-01.html").unlink()
    elif damage == "corrupt_json":
        (output / "daily/2026-08-01.json").write_text("broken json")
    elif damage == "missing_latest":
        (output / "latest.html").unlink()
    result = publication.publish_reports(runtime, rebuild=damage == "rebuild")
    assert result["rendered_reports"] == (0 if damage == "missing_manifest" else 1)
    assert report.id in (output / "latest.html").read_text()
    assert json.loads(publication.archive_paths(output, report)[1].read_text())["context"]["gas"] == saved_gas
    assert publication.publish_reports(runtime)["rendered_reports"] == 0


@pytest.mark.ydb
def test_local_artifact_loss_recovers_from_canonical_ydb(tmp_path: Path) -> None:
    import shutil

    from zont_analyzer.application.pilot import reports_directory

    runtime = _runtime(tmp_path)
    report = _daily_reports(runtime, 1)[0]
    publication.publish_reports(runtime)
    output = reports_directory(runtime)
    shutil.rmtree(output / "daily")
    (output / "reports.json").unlink()
    (output / "latest.html").unlink()
    result = publication.publish_reports(runtime)
    assert result["reports"] == 1
    assert report.id in (output / "latest.html").read_text()
    assert (output / "daily/2026-08-01.json").is_file()
    assert publication.publish_reports(runtime)["rendered_reports"] == 0


@pytest.mark.ydb
def test_settings_changes_refresh_only_dependent_history_without_ai_or_gas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zont_analyzer.application.reasoning_context import report_facts_fingerprint

    runtime = _runtime(tmp_path)
    reports = _daily_reports(runtime, 2)
    for report in reports:
        report.ai_used = True
        report.summary = "Original interpretation"
        report.context["control_settings_history"] = {
            "device_id": "fixture", "circuit_id": "1", "versions": [],
        }
        report.context["ai_facts_fingerprint"] = report_facts_fingerprint(report)
        runtime.db.save_report(report, report.summary)
    publication.publish_reports(runtime, batch_size=8)
    before = runtime.db.report(reports[0].id)
    other = runtime.db.report(reports[1].id)
    assert before is not None and other is not None
    changed = {**before.context["control_settings_history"], "versions": [{"version": "changed"}]}
    calls = []

    def history(device, circuit, start, end):
        calls.append((device, circuit, start, end))
        return changed

    def forbidden(*args, **kwargs):
        raise AssertionError("settings refresh must not recalculate gas or request AI")

    monkeypatch.setattr(runtime.db, "control_settings_history", history)
    monkeypatch.setattr(GasService, "refresh", forbidden)
    monkeypatch.setattr(GasService, "refresh_cost", forbidden)
    at = int((before.period_start + timedelta(hours=12)).timestamp() * 1_000_000)
    _record_change(runtime.db, "control-settings", "fixture", {"change_start": at, "change_end": at})
    result = publication.publish_reports(runtime, batch_size=8)
    after = runtime.db.report(before.id)
    assert result["rendered_reports"] == 1
    assert calls == [("fixture", "1", before.period_start, before.period_end)]
    assert after is not None and after.summary == before.summary and after.ai_used
    assert after.context["ai_facts_fingerprint"] == before.context["ai_facts_fingerprint"]
    assert after.context["control_settings_interpretation_stale"] is True
    assert runtime.db.report(other.id) == other
    assert publication.publish_reports(runtime, batch_size=8)["rendered_reports"] == 0
