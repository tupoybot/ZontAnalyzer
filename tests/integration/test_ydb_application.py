from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.ydb_support import make_database
from zont_analyzer.adapters.ydb import application
from zont_analyzer.domain import TelemetryPoint


@pytest.mark.ydb
def test_adaptive_samples_preserve_rows_and_period_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_database(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    step = timedelta(minutes=3)
    end = start + 16 * step
    offsets = [offset * step for offset in range(-1, 17)]
    for boundary in (3, 13):
        offsets.extend(boundary * step + timedelta(seconds=offset) for offset in (1, 2))
    points = [
        TelemetryPoint(
            device_id="fixture", source_type="history", entity_id="room", metric_key="temperature",
            timestamp_utc=start + offset,
            value_num=None if index % 3 == 1 else float(index),
            value_text=str(index) if index % 3 == 1 else None,
            quality="invalid" if index in {3, 10} else "valid",
        )
        for index, offset in enumerate(sorted(offsets), start=-1)
    ]
    other_series = points[0].model_copy(update={"entity_id": "other", "timestamp_utc": start})
    db.telemetry.write_window(
        device_id="fixture", data_type="history", start=points[0].timestamp_utc,
        end=end + timedelta(seconds=1), points=[*reversed(points), other_series],
    )
    series_id = next(item["id"] for item in db.list_series() if item["entity_id"] == "room")
    expected = db.telemetry.read_samples(series_id, start, end)
    assert [
        (row["timestamp_utc"], row["value_num"], row["value_text"], row["quality"])
        for row in expected
    ] == [
        (int(point.timestamp_utc.timestamp()), point.value_num, point.value_text, point.quality)
        for point in points[1:-1]
    ]

    read_samples, read_table = db.telemetry.read_samples, db.storage.read_table
    calls: list[str] = []
    stream_limits: list[int] = []

    def track_sql(*args, **kwargs):
        calls.append("sql")
        return read_samples(*args, **kwargs)

    def track_stream(*args, **kwargs):
        calls.append("stream")
        stream_limits.append(kwargs["row_limit"])
        return read_table(*args, **kwargs)

    monkeypatch.setattr(db.telemetry, "read_samples", track_sql)
    monkeypatch.setattr(db.storage, "read_table", track_stream)
    monkeypatch.setattr(application, "SAMPLE_QUERY_FIRST_PAGE", 3)
    monkeypatch.setattr(application, "SAMPLE_QUERY_TAIL_SECONDS", 4)
    monkeypatch.setattr(application, "SAMPLE_READ_TABLE_PAGE", 4)
    assert list(db._samples(series_id, start, start + 3 * step)) == expected[:3]
    assert list(db._samples(series_id, end + step, end + 2 * step)) == []
    assert list(db._samples(series_id, end, end)) == []
    assert "stream" not in calls
    calls.clear()
    with monkeypatch.context() as sql_only:
        sql_only.setattr(application, "SAMPLE_QUERY_FIRST_PAGE", len(expected))
        fingerprint = db.period_data_revision(start, end)
        assert calls and "stream" not in calls

    # Comparing all rows in order catches loss and duplication at the
    # SQL handoff as well as boundaries between stream pages.
    calls.clear()
    assert list(db._samples(series_id, start, end)) == expected
    assert calls[:1] == ["sql"] and calls.count("stream") >= 2
    assert all(0 < limit <= 4 for limit in stream_limits)
    calls.clear()
    tail_end = start + 3 * step + timedelta(seconds=3)
    assert list(db._samples(series_id, start, tail_end)) == expected[:6]
    assert calls == ["sql", "sql"]
    calls.clear()
    tail_end = start + 13 * step + timedelta(seconds=3)
    assert list(db._samples(series_id, start, tail_end)) == expected[:-2]
    assert calls[:1] == ["sql"] and calls[-1:] == ["sql"] and "stream" in calls
    calls.clear()
    db.set_app_meta("telemetry-day:2026-01-01", "force-fingerprint-cache-miss")
    assert db.period_data_revision(start, end) == fingerprint
    assert "stream" in calls


@pytest.mark.ydb
@pytest.mark.parametrize("dense_tail", [False, True])
def test_density_probe_finishes_sparse_tail_and_continues_on_underestimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dense_tail: bool,
) -> None:
    db = make_database(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(seconds=61)
    suffix = list(range(31, 43)) if dense_tail else [51]
    offsets = [0, 10, 20, 30, *suffix]
    points = [
        TelemetryPoint(
            device_id="fixture", source_type="history", entity_id="room", metric_key="temperature",
            timestamp_utc=start + timedelta(seconds=offset), value_num=float(offset),
        )
        for offset in [-1, *offsets, 61]
    ]
    db.telemetry.write_window(
        device_id="fixture", data_type="history", start=points[0].timestamp_utc,
        end=end + timedelta(seconds=1), points=points,
    )
    series_id = db.list_series()[0]["id"]
    read_samples, read_table = db.telemetry.read_samples, db.storage.read_table
    reads: list[tuple[str, int]] = []

    def track_sql(*args, **kwargs):
        reads.append(("sql", kwargs["limit"]))
        return read_samples(*args, **kwargs)

    def track_stream(*args, **kwargs):
        reads.append(("stream", kwargs["row_limit"]))
        return read_table(*args, **kwargs)

    monkeypatch.setattr(db.telemetry, "read_samples", track_sql)
    monkeypatch.setattr(db.storage, "read_table", track_stream)
    monkeypatch.setattr(application, "SAMPLE_QUERY_FIRST_PAGE", 3)
    monkeypatch.setattr(application, "SAMPLE_QUERY_TAIL_SECONDS", 4)
    monkeypatch.setattr(application, "SAMPLE_READ_TABLE_PAGE", 4)
    assert db.fetch_samples(series_id, start, end) == [
        (start + timedelta(seconds=offset), float(offset)) for offset in offsets
    ]
    # The prefix and requested time range are identical in both cases.
    # If the bounded probe fills up, the denser-than-expected suffix must continue.
    assert reads[:2] == [("sql", 4), ("sql", 4)]
    assert all(0 < limit <= 4 for _, limit in reads)
    if dense_tail:
        assert reads[2][0] == "stream"
    else:
        assert len(reads) == 2


@pytest.mark.ydb
def test_timestamp_history_stream_preserves_valid_presence_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = make_database(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(seconds=10002)
    points = [TelemetryPoint(
        device_id="fixture", source_type="temperature", entity_id="room", metric_key="temperature",
        timestamp_utc=start + timedelta(seconds=index),
        value_num=None if index == 0 else 20.0,
        quality="invalid" if index == 9999 else "valid",
    ) for index in range(-1, 10004)]
    for offset in range(0, len(points), 2000):
        db.telemetry.write_window(device_id="fixture", data_type="history",
                                  start=start - timedelta(seconds=1), end=end + timedelta(seconds=2),
                                  points=points[offset:offset + 2000])
    series_id = db.list_series()[0]["id"]
    read_table = db.storage.read_table
    projected_columns: list[list[str]] = []

    def track(table, *, columns, key_range, consume):
        projected_columns.append(columns)
        return read_table(table, columns=columns, key_range=key_range, consume=consume)

    monkeypatch.setattr(db.storage, "read_table", track)
    expected = [start + timedelta(seconds=index) for index in range(10002) if index != 9999]
    assert db.fetch_sample_timestamps(series_id, start, end) == expected
    assert projected_columns == [["timestamp_utc", "quality"]]
    assert db.fetch_sample_timestamps(series_id, end, end) == []


@pytest.mark.ydb
def test_daily_comparison_preserves_historical_algorithm_versions(tmp_path: Path) -> None:
    from tests.integration.test_ydb_reports import _report
    from zont_analyzer.application.comparison_context import daily_history

    db = make_database(tmp_path)
    original = _report(report_id="historical-v1")
    original.algorithm_version = "report-v1"
    recent = original.model_copy(deep=True, update={
        "id": "historical-v2", "algorithm_version": "report-v2",
        "generated_at": original.generated_at + timedelta(hours=1),
    })
    db.save_report(original, "original")
    db.save_report(recent, "recent")
    assert [item.id for item in db.daily_reports(original.period_start, original.period_end)] == [recent.id]
    assert [item.id for item in daily_history(db, original.period_start, original.period_end)] == [
        original.id, recent.id,
    ]


@pytest.mark.ydb
def test_application_observations_preserve_unknowns_and_previous(tmp_path: Path) -> None:
    db = make_database(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    db.save_devices([{"device_id": "fixture", "name": "Fixture"}])
    points = [TelemetryPoint(device_id="fixture", source_type="temperature", entity_id="room",
                             metric_key="temperature", timestamp_utc=start + timedelta(seconds=i),
                             value_num=value, quality=quality)
              for i, value, quality in [(0, 20.0, "valid"), (1, None, "invalid"), (2, 0.0, "valid")]]
    db.telemetry.write_window(device_id="fixture", data_type="history", start=start,
                              end=start + timedelta(hours=1), points=points)
    series = db.list_series()[0]["id"]
    observations = db.fetch_numeric_observations(series, start + timedelta(seconds=1),
                                                 start + timedelta(hours=1), include_previous=True)
    assert [value for _, value in observations] == [20.0, None, 0.0]
    assert db.latest_sample_time() == start + timedelta(seconds=2)
    assert db.earliest_sample_time() == start
    assert db.list_devices()[0]["raw"]["name"] == "Fixture"
    revision = db.period_data_revision(start, start + timedelta(hours=1))
    db.telemetry.write_window(device_id="fixture", data_type="history", start=start,
                              end=start + timedelta(hours=1), points=points)
    assert db.period_data_revision(start, start + timedelta(hours=1)) == revision


@pytest.mark.ydb
def test_imported_markers_only_change_with_semantic_data(tmp_path: Path) -> None:
    from tests.integration.test_ydb_reports import _report

    db = make_database(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    db.set_app_meta("telemetry-day:2026-01-01", "imported-marker")
    original = db.legacy_period_data_revision(start, end)
    point = TelemetryPoint(device_id="fixture", source_type="temperature", entity_id="room",
                           metric_key="temperature", timestamp_utc=start, value_num=20)
    db.telemetry.write_window(device_id="fixture", data_type="history", start=start, end=end, points=[point])
    changed = db.legacy_period_data_revision(start, end)
    assert changed != original
    db.telemetry.write_window(device_id="fixture", data_type="history", start=start, end=end, points=[point])
    assert db.legacy_period_data_revision(start, end) == changed
    report = _report()
    report.context["input_revision"] = {"telemetry": original}
    db.save_report(report, "original rendered text")
    assert db.upgrade_report_telemetry_revision(report.id, original, changed)
    assert not db.upgrade_report_telemetry_revision(report.id, original, "stale")
    assert db.report(report.id).context["input_revision"]["telemetry"] == changed
    assert db.seed_source_event_report_baselines() == 1
    assert db.seed_source_event_report_baselines() == 0


@pytest.mark.ydb
def test_incompatible_schema_version_is_rejected_before_creation(tmp_path: Path) -> None:
    db = make_database(tmp_path, fresh_schema=True)
    db.storage.execute("DROP TABLE `data_gaps`;")
    db.storage.execute("UPSERT INTO metadata (name,value) VALUES ('schema_version','1');")
    with pytest.raises(ValueError, match="unsupported YDB schema version"):
        db.initialize()
    tables = {entry.name for entry in db.storage.driver.scheme_client.list_directory(db.storage.path).children}
    assert "data_gaps" not in tables


@pytest.mark.ydb
def test_incompatible_schema_hash_is_rejected_before_creation(tmp_path: Path) -> None:
    db = make_database(tmp_path, fresh_schema=True)
    db.storage.execute("DROP TABLE `data_gaps`;")
    db.storage.execute("UPSERT INTO metadata (name,value) VALUES ('schema_hash','incompatible');")
    with pytest.raises(ValueError, match="explicit migration"):
        db.initialize()
    tables = {entry.name for entry in db.storage.driver.scheme_client.list_directory(db.storage.path).children}
    assert "data_gaps" not in tables
