from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from tests.ydb_support import make_database, make_runtime, seed_samples
from zont_analyzer.adapters.ydb.application import Database
from zont_analyzer.application import publication
from zont_analyzer.domain import QualityResult, Report, TelemetryPoint
from zont_analyzer.reports import chart_data
from zont_analyzer.reports.chart_data import (
    CHART_DATA_SCHEMA_VERSION,
    MAX_POINTS_PER_SERIES,
    _cache_key,
    _point_dicts,
    build_chart_data,
    cached_chart_data,
)


def _report(context: dict) -> Report:
    start = datetime(2026, 9, 1, tzinfo=UTC)
    return Report(
        id="report:daily:chart-data:report-v2",
        kind="daily",
        period_start=start,
        period_end=start + timedelta(days=2),
        generated_at=start + timedelta(days=2),
        timezone="UTC",
        context=context,
        quality=QualityResult(
            score=1, coverage_pct=100, max_gap_seconds=0, stuck_pct=0, implausible_jumps=0, sample_count=1,
        ),
        summary="Отчёт",
    )


def test_seasonal_daily_chart_does_not_read_raw_climate_but_keeps_engineering_series() -> None:
    db = Mock(spec=Database)
    db.list_series.return_value = [
        {"id": 1, "device_id": "device", "source_type": "sensor", "entity_id": "room",
         "metric_key": "temperature", "role": "control_temperature"},
        {"id": 2, "device_id": "device", "source_type": "sensor", "entity_id": "flow",
         "metric_key": "temperature", "role": "flow_temperature"},
    ]
    report = _report({"seasonal_overview": {"days": [{"day": "2026-09-01", "included": True}]}}).model_copy(
        update={"kind": "seasonal"},
    )
    db.fetch_numeric_observations.return_value = [(report.period_start, 42.0)]

    packet = build_chart_data(db, report)

    assert packet is not None
    assert set(packet["series"]) == {"flow_temperature"}
    db.fetch_numeric_observations.assert_called_once_with(
        2, report.period_start, report.period_end, include_previous=False,
    )


def test_legacy_season_chart_uses_only_an_unambiguous_control_temperature() -> None:
    db = Mock(spec=Database)
    row = {"id": 1, "device_id": "device", "source_type": "sensor", "entity_id": "room",
           "metric_key": "temperature", "role": "control_indoor_temperature"}
    db.list_series.return_value = [row]
    report = _report({"seasonal_overview": {"days": []}}).model_copy(update={"kind": "seasonal"})
    db.fetch_numeric_observations.return_value = [(report.period_start, 22.0)]

    packet = build_chart_data(db, report)

    assert packet is not None
    assert set(packet["series"]) == {"control_temperature"}
    db.list_series.return_value = [row, {**row, "id": 2, "entity_id": "other"}]
    assert build_chart_data(db, report) is None


def test_legacy_season_chart_adds_missing_room_to_saved_engineering_packet() -> None:
    db = Mock(spec=Database)
    db.list_series.return_value = [
        {"id": 1, "device_id": "device", "source_type": "sensor", "entity_id": "room",
         "metric_key": "temperature", "role": "control_indoor_temperature"},
    ]
    report = _report({}).model_copy(update={"kind": "seasonal"})
    digest = _cache_key(report)[1]
    db.get_app_meta.return_value = chart_data._encode_chart_cache(
        digest, {"series": {"flow_temperature": {"points": []}}},
    )
    db.fetch_numeric_observations.return_value = [(report.period_start, 21.0), (report.period_end, 22.0)]

    packet = cached_chart_data(db, report)

    assert packet is not None
    assert set(packet["series"]) == {"control_temperature", "flow_temperature"}
    db.set_report_chart_cache.assert_called_once()


@pytest.mark.ydb
def test_chart_data_reuses_report_selected_series_and_keeps_observed_gap(tmp_path) -> None:
    db: Database = make_database(tmp_path)
    start = datetime(2026, 9, 1, tzinfo=UTC)
    selected = [
        TelemetryPoint(
            device_id="device-a", source_type="sensor", entity_id="room-a", metric_key="temperature",
            timestamp_utc=start + timedelta(minutes=index if index < 500 else index + 240),
            value_num=20 + (index % 11), unit="°C",
        )
        for index in range(960)
    ]
    other = [
        TelemetryPoint(
            device_id="device-b", source_type="sensor", entity_id="room-b", metric_key="temperature",
            timestamp_utc=start + timedelta(minutes=index), value_num=99, unit="°C",
        )
        for index in range(3)
    ]
    seed_samples(db,
        [*selected, *other], {"room-a": "control_indoor_temperature", "room-b": "control_indoor_temperature"},
    )
    report = _report({"temporal_evidence": {"signals": {
        "control": {
            "role": "control_temperature",
            "identity": "device-a/sensor/room-a/temperature",
        },
    }}})

    packet = build_chart_data(db, report)

    assert packet is not None
    points = packet["series"]["control_temperature"]["points"]
    assert 2 <= len(points) <= MAX_POINTS_PER_SERIES
    assert {item["value"] for item in points} != {99.0}
    timestamps = [datetime.fromisoformat(item["timestamp"]) for item in points]
    assert any((right - left) >= timedelta(hours=4) for left, right in zip(timestamps, timestamps[1:], strict=False))
    assert any(item.get("gap_before") is True for item in points)


@pytest.mark.ydb
def test_chart_data_exposes_explicit_ch_dhw_and_concurrent_state_bands(tmp_path) -> None:
    db: Database = make_database(tmp_path)
    start = datetime(2026, 9, 1, tzinfo=UTC)
    seed_samples(db, [
        TelemetryPoint(
            device_id="device", source_type="z3k_boiler_adapter", entity_id="boiler", metric_key="s",
            timestamp_utc=start, value_text="['ch', 'fl']",
        ),
        TelemetryPoint(
            device_id="device", source_type="z3k_boiler_adapter", entity_id="boiler", metric_key="s",
            timestamp_utc=start + timedelta(minutes=5), value_text="['dhw', 'fl']",
        ),
        TelemetryPoint(
            device_id="device", source_type="z3k_boiler_adapter", entity_id="boiler", metric_key="s",
            timestamp_utc=start + timedelta(minutes=10), value_text="['ch', 'dhw', 'fl']",
        ),
        TelemetryPoint(
            device_id="device", source_type="z3k_boiler_adapter", entity_id="boiler", metric_key="s",
            timestamp_utc=start + timedelta(minutes=15), value_text="[]",
        ),
    ])

    packet = build_chart_data(db, _report({}))

    assert packet is not None
    assert packet["series"] == {}
    assert [band["state"] for band in packet["state_bands"]] == ["ch", "dhw", "concurrent"]


def test_setpoint_holds_across_scheduler_gap_but_explicit_invalid_breaks_line() -> None:
    start = datetime(2026, 9, 1, tzinfo=UTC)
    held = _point_dicts([
        (start, 22.0),
        (start + timedelta(hours=4), 22.0),
    ], stateful=True)
    assert not any(point.get("gap_before") for point in held)

    invalid = _point_dicts([
        (start, 22.0),
        (start + timedelta(hours=1), None),
        (start + timedelta(hours=2), 22.0),
    ], stateful=True)
    assert invalid[-1]["gap_before"] is True


def test_decimation_keeps_both_edges_of_setpoint_change() -> None:
    start = datetime(2026, 9, 1, tzinfo=UTC)
    points = [(start + timedelta(minutes=index), float(20 if index < 500 else 22)) for index in range(1000)]
    decimated = _point_dicts(points, stateful=True)
    timestamps = {datetime.fromisoformat(point["timestamp"]) for point in decimated}
    assert start + timedelta(minutes=499) in timestamps
    assert start + timedelta(minutes=500) in timestamps


@pytest.mark.ydb
def test_publication_passes_chart_packet_to_archive_renderer(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    start = datetime(2026, 9, 1, tzinfo=UTC)
    seed_samples(runtime.db, [
        TelemetryPoint(
            device_id="device", source_type="sensor", entity_id="room", metric_key="temperature",
            timestamp_utc=start + timedelta(hours=index), value_num=20 + index / 10, unit="°C",
        )
        for index in range(3)
    ], {"room": "control_indoor_temperature"})
    report = _report({"temporal_evidence": {"signals": {
        "control": {"role": "control_temperature", "identity": "device/sensor/room/temperature"},
    }}})
    runtime.db.save_report(report, "canonical report is unchanged")

    publication.publish_reports(runtime, now=start + timedelta(days=3))

    rendered = (tmp_path / "reports" / "daily" / "2026-09-01.html").read_text(encoding="utf-8")
    assert 'data-chart="climate"' in rendered
    assert "Контрольная температура" in rendered


@pytest.mark.ydb
def test_chart_data_cache_reuses_canonical_report_and_invalidates_on_change(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: Database = make_database(tmp_path)
    start = datetime(2026, 9, 1, tzinfo=UTC)
    seed_samples(db, [
        TelemetryPoint(
            device_id="device", source_type="sensor", entity_id="room", metric_key="temperature",
            timestamp_utc=start + timedelta(hours=index), value_num=20 + index / 10, unit="°C",
        )
        for index in range(3)
    ], {"room": "control_indoor_temperature"})
    report = _report({"temporal_evidence": {"signals": {
        "control": {"role": "control_temperature", "identity": "device/sensor/room/temperature"},
    }}})
    original_fetch = db.fetch_numeric_observations
    calls: list[int] = []

    def counting_fetch(*args, **kwargs):
        calls.append(1)
        return original_fetch(*args, **kwargs)

    monkeypatch.setattr(db, "fetch_numeric_observations", counting_fetch)

    assert cached_chart_data(db, report) is not None
    assert len(calls) == 1
    assert cached_chart_data(db, report) is not None
    assert len(calls) == 1
    db.save_report(report, report.summary)
    stored = db.report(report.id)
    assert stored is not None
    assert _cache_key(stored) == _cache_key(report)
    assert cached_chart_data(db, stored) is not None
    assert len(calls) == 1
    assert cached_chart_data(db, report.model_copy(update={"summary": "Пересчитанный отчёт"})) is not None
    assert len(calls) == 2
    assert db.get_app_meta(_cache_key(report)[0])


@pytest.mark.ydb
def test_chart_cache_has_one_row_across_repeated_report_revisions(tmp_path, monkeypatch) -> None:
    db = make_database(tmp_path)
    monkeypatch.setattr(chart_data, "build_chart_data", lambda _db, report: {"summary": report.summary})
    report = _report({})
    for revision in range(20):
        report = report.model_copy(update={"summary": f"revision {revision}"})
        db.save_report(report, report.summary)
        assert cached_chart_data(db, report) == {"summary": report.summary}
    rows = db.storage.execute("SELECT key FROM app_meta WHERE key LIKE 'chart-data:%';")[0].rows
    assert [row.key for row in rows] == [_cache_key(report)[0]]


@pytest.mark.ydb
def test_chart_cache_legacy_packet_is_reused_without_reading_telemetry(tmp_path, monkeypatch) -> None:
    db = make_database(tmp_path)
    report = _report({})
    db.save_report(report, report.summary)
    key, digest = _cache_key(report)
    legacy_key = f"chart-data:v2:{key.rsplit(':', 1)[1]}:{digest}"
    packet = {"timezone": "UTC", "series": {"retained": {"points": [1, 2]}}}
    encoded = json.dumps({"schema_version": CHART_DATA_SCHEMA_VERSION, "report_digest": digest, "data": packet})
    db.set_app_meta(legacy_key, encoded)

    def no_build(*_args):
        raise AssertionError("legacy migration must retain the published observations")

    monkeypatch.setattr(chart_data, "build_chart_data", no_build)
    assert cached_chart_data(db, report) == packet
    assert json.loads(db.get_app_meta(key))["data"] == packet
    assert db.get_app_meta(legacy_key) == encoded


@pytest.mark.ydb
def test_chart_cache_delayed_writer_cannot_replace_new_canonical_packet(tmp_path, monkeypatch) -> None:
    db = make_database(tmp_path)
    original = _report({})
    refreshed = original.model_copy(update={"summary": "new canonical report"})
    db.save_report(original, original.summary)
    packet = {"series": {"current": {"points": [2]}}}

    def delayed_build(*_args):
        db.save_report(refreshed, refreshed.summary)
        chart_data._store_chart_cache(db, refreshed, packet)
        return {"series": {"old": {"points": [1]}}}

    monkeypatch.setattr(chart_data, "build_chart_data", delayed_build)
    cached_chart_data(db, original)
    key, digest = _cache_key(refreshed)
    stored = json.loads(db.get_app_meta(key))
    assert stored["report_digest"] == digest
    assert stored["data"] == packet


@pytest.mark.ydb
def test_held_setpoint_spans_report_but_stops_at_explicit_unknown(tmp_path):
    db: Database = make_database(tmp_path)
    report = _report({})
    start = report.period_start
    seed_samples(db, [
        TelemetryPoint(device_id='d', source_type='z3k_heating_circuit', entity_id='h', metric_key='target_temp',
                       timestamp_utc=start - timedelta(days=1), value_num=22),
    ], {'h': 'target_temperature'})
    packet = build_chart_data(db, report)
    points = packet['series']['target_temperature']['points']
    assert points[0]['timestamp'] == start.isoformat()
    assert points[-1]['timestamp'] == report.period_end.isoformat()
    assert all(p['value'] == 22 for p in points)
    unknown = start + timedelta(hours=3)
    seed_samples(db, [
        TelemetryPoint(device_id='d', source_type='z3k_heating_circuit', entity_id='h', metric_key='target_temp',
                       timestamp_utc=unknown, value_num=None, quality='invalid'),
    ])
    packet = build_chart_data(db, report)
    points = packet['series']['target_temperature']['points']
    assert points[-1]['timestamp'] == unknown.isoformat()
    assert points[-1]['value'] == 22
