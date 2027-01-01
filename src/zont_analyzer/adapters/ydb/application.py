"""Application operations backed exclusively by native YDB repositories."""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import ydb  # type: ignore[import-untyped]

from zont_analyzer.domain import Report, SourceEvent
from zont_analyzer.domain.periods import midnight

from .ai_usage import AiUsageRepository
from .database import Transaction, YdbConfig, YdbDatabase
from .feedback import FeedbackRepository
from .jobs import JobLeaseRepository, UsageLedger
from .owner import OwnerRepository
from .owner_experiments import OwnerExperimentsRepository
from .reports import ReportRepository
from .sample_bounds import sample_bounds
from .telemetry import TelemetryRepository, bump_revision, encode, utc_seconds

SAMPLE_QUERY_FIRST_PAGE = 256
SAMPLE_READ_TABLE_PAGE = 8192
SAMPLE_QUERY_TAIL_SECONDS = 128


class Database:
    def __init__(self, config: YdbConfig | YdbDatabase) -> None:
        self.storage = config if isinstance(config, YdbDatabase) else YdbDatabase(config)
        self.telemetry = TelemetryRepository(self.storage)
        self.owner = OwnerRepository(self.storage)
        self.reports = ReportRepository(self.storage)
        self.jobs = JobLeaseRepository(self.storage)
        self.usage = UsageLedger(self.storage)
        self.ai_usage = AiUsageRepository(self.storage)
        self.feedback = FeedbackRepository(self.storage)
        self.owner_experiments = OwnerExperimentsRepository(self.storage)
        self.experiments_for_report = self.owner_experiments.experiments_for_report
        self.save_owner_experiment = self.owner_experiments.save_owner_experiment
        self.recommendations = self.feedback.recommendations
        self.recommendation = self.feedback.recommendation
        self.recommendation_views_for_report = self.feedback.recommendation_views_for_report
        self.recommendation_feedback = self.feedback.recommendation_feedback
        self.recommendation_status_counts = self.feedback.recommendation_status_counts
        self.stale_recommendation_count = self.feedback.stale_recommendation_count
        self.expire_stale_recommendations = self.feedback.expire_stale_recommendations
        self.set_recommendation_feedback = self.feedback.set_recommendation_feedback
        self.intervention_history = self.feedback.intervention_history
        self.mark_applied = self.feedback.mark_applied
        self.reject = self.feedback.reject
        self.flush_log_outbox = self.feedback.flush_log_outbox

    def initialize(self) -> None:
        self.storage.initialize()

    def close(self) -> None:
        self.storage.close()

    @property
    def identity(self) -> str:
        return hashlib.sha256((self.storage.config.endpoint + self.storage.path).encode()).hexdigest()

    def get_schema_revision(self) -> str:
        rows = self.storage.execute("SELECT value FROM metadata WHERE name='schema_version';")[0].rows
        return str(rows[0].value)

    def save_devices(self, devices: Any) -> int:
        from zont_analyzer.adapters.zont_readonly.equipment import equipment_facts
        from zont_analyzer.application.owner_context import OwnerContextStore

        captured_at = datetime.now(UTC).isoformat()
        wrapped = []
        for device in devices:
            identifier = str(device.get("device_id") or device.get("id") or "")
            if not identifier:
                continue
            wrapped.append({"id": identifier, "name": str(device.get("name") or device.get("alias") or identifier),
                            "model": device.get("devtype") or device.get("model"), "raw": device,
                            "discovered_at": captured_at})
        saved = self.telemetry.save_devices(wrapped)
        store = OwnerContextStore(self)
        for device in wrapped:
            raw = device["raw"]
            facts = raw.get("_equipment", equipment_facts(raw))
            if "_equipment" in raw and isinstance(facts, dict):
                facts = dict(facts)
                for field in ("coordinates", "boiler_model"):
                    facts.setdefault(field, {"value": None, "source": f"zont:devices.{field}:unavailable_or_ambiguous"})
            if isinstance(facts, dict) and facts:
                store.observe_auto(device["id"], facts)
        return saved

    def list_devices(self) -> list[dict[str, Any]]:
        result = []
        for device in self.telemetry.list_devices():
            if "raw" in device:
                result.append(device)
                continue
            device_id = str(device.get("device_id") or device.get("id"))
            result.append({"id": device_id, "name": str(device.get("name") or device.get("alias") or device_id),
                           "model": device.get("devtype") or device.get("model"), "raw": device})
        return result

    def control_settings_history(
        self, device_id: str, circuit_id: str, start: datetime, end: datetime,
    ) -> dict[str, Any]:
        from .control_history import period_history

        return period_history(self.storage, device_id, circuit_id, start, end)

    def list_series(self) -> list[dict[str, Any]]:
        return self.telemetry.list_series()

    def upsert_entity(self, **values: Any) -> None:
        self.telemetry.upsert_entity(**values)

    def update_series_role(
        self, series_id: int, role: str, display_name: str | None = None, *,
        confidence: float | None = None, provenance: str | None = None, origin: str | None = None,
    ) -> None:
        def write(tx: Transaction) -> None:
            rows = tx.execute("DECLARE $id AS Int64; SELECT * FROM telemetry_series VIEW by_id WHERE id=$id;",
                              {"$id": series_id})[0].rows
            if not rows:
                return
            row = rows[0]
            payload = json.loads(row.payload)
            payload["role"] = role
            if display_name:
                payload["display_name"] = display_name
            for key, value in {"confidence": confidence, "provenance": provenance, "origin": origin}.items():
                if value is not None:
                    payload[key] = value
            encoded = encode(payload)
            if encoded == row.payload:
                return
            tx.execute(
                "DECLARE $device AS Utf8; DECLARE $source AS Utf8; DECLARE $entity AS Utf8; "
                "DECLARE $metric AS Utf8; DECLARE $payload AS Utf8; UPDATE telemetry_series "
                "SET payload=$payload WHERE device_id=$device AND source_type=$source "
                "AND entity_id=$entity AND metric_key=$metric;",
                {"$device": row.device_id, "$source": row.source_type, "$entity": row.entity_id,
                 "$metric": row.metric_key, "$payload": encoded},
            )
            bump_revision(tx, "series:" + row.device_id)
        self.storage.transaction(write)

    def _samples(self, series_id: int, start: datetime, end: datetime) -> Iterator[dict[str, Any]]:
        start_seconds, end_seconds = utc_seconds(start), utc_seconds(end)
        if end_seconds <= start_seconds:
            return

        # A sentinel row lets small and exactly-at-threshold ranges stay on
        # Query API. Only a genuinely longer prefix pays the ReadTable setup.
        first_page = self.telemetry.read_samples(
            series_id, start, end, limit=SAMPLE_QUERY_FIRST_PAGE + 1,
        )
        yield from first_page
        if len(first_page) <= SAMPLE_QUERY_FIRST_PAGE:
            return
        first_timestamp = first_page[0]["timestamp_utc"]
        after = first_page[-1]["timestamp_utc"]
        del first_page

        tail_slots = end_seconds - after - 1
        elapsed = after - first_timestamp
        # A single bounded Query API probe avoids paying ReadTable setup for
        # a short, regularly sampled suffix. The estimate selects the API
        # only; a full probe always continues below, so correctness never
        # depends on sample cadence being regular.
        if (tail_slots > SAMPLE_QUERY_TAIL_SECONDS and elapsed > 0
                and tail_slots * SAMPLE_QUERY_FIRST_PAGE
                <= SAMPLE_QUERY_TAIL_SECONDS * elapsed):
            probe = self.telemetry.read_samples(
                series_id, start, end, after=after, limit=SAMPLE_QUERY_TAIL_SECONDS,
            )
            yield from probe
            if len(probe) < SAMPLE_QUERY_TAIL_SECONDS:
                return
            after = probe[-1]["timestamp_utc"]
            del probe

        key_type = ydb.TupleType().add_element(ydb.PrimitiveType.Int64).add_element(ydb.PrimitiveType.Int64)
        while True:
            # Timestamps are unique integer seconds within one series. When
            # the remaining interval has at most 128 possible keys, one
            # bounded YQL page is cheaper than opening another stream.
            tail_slots = end_seconds - after - 1
            if tail_slots <= SAMPLE_QUERY_TAIL_SECONDS:
                if tail_slots > 0:
                    yield from self.telemetry.read_samples(
                        series_id, start, end, after=after, limit=tail_slots,
                    )
                return

            key_range = ydb.KeyRange(
                ydb.KeyBound.exclusive((series_id, after), key_type),
                ydb.KeyBound.exclusive((series_id, end_seconds), key_type),
            )

            def read_page(rows: Iterator[Any]) -> list[dict[str, Any]]:
                # The RPC row_limit bounds the stream; consume it completely
                # so the server can finish the request and return its metadata.
                return [dict(row) for row in rows]

            page = self.storage.read_table(
                "telemetry_samples",
                columns=["series_id", "timestamp_utc", "value_num", "value_text", "quality", "ingested_at"],
                key_range=key_range,
                consume=read_page,
                row_limit=SAMPLE_READ_TABLE_PAGE,
            )
            if not page:
                return
            after = page[-1]["timestamp_utc"]
            yield from page
            if len(page) < SAMPLE_READ_TABLE_PAGE:
                return
            del page

    def fetch_samples(self, series_id: int, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        return [(datetime.fromtimestamp(row["timestamp_utc"], UTC), float(row["value_num"]))
                for row in self._samples(series_id, start, end)
                if row["quality"] == "valid" and row["value_num"] is not None]

    def fetch_numeric_observations(
        self, series_id: int, start: datetime, end: datetime, *, include_previous: bool = False,
    ) -> list[tuple[datetime, float | None]]:
        rows = list(self._samples(series_id, start, end)) if end > start else []
        if include_previous:
            previous = self.storage.execute(
                "DECLARE $id AS Int64; DECLARE $start AS Int64; SELECT * FROM telemetry_samples "
                "WHERE series_id=$id AND timestamp_utc < $start ORDER BY timestamp_utc DESC LIMIT 1;",
                {"$id": series_id, "$start": utc_seconds(start)},
            )[0].rows
            rows = [dict(row) for row in previous] + rows
        return [(datetime.fromtimestamp(row["timestamp_utc"], UTC),
                 float(row["value_num"]) if row["quality"] == "valid" and row["value_num"] is not None
                 and math.isfinite(row["value_num"]) else None) for row in rows]

    def fetch_text_samples(self, series_id: int, start: datetime, end: datetime) -> list[tuple[datetime, str]]:
        return [(datetime.fromtimestamp(row["timestamp_utc"], UTC), str(row["value_text"]))
                for row in self._samples(series_id, start, end)
                if row["quality"] == "valid" and row["value_text"] is not None]

    def fetch_sample_timestamps(self, series_id: int, start: datetime, end: datetime) -> list[datetime]:
        # ReadTable is intended for large ranges and avoids the per-row YQL
        # read charge when reliability inspects the device's history.
        if end <= start:
            return []
        key_type = ydb.TupleType().add_element(ydb.PrimitiveType.Int64).add_element(ydb.PrimitiveType.Int64)
        key_range = ydb.KeyRange(
            ydb.KeyBound.inclusive((series_id, utc_seconds(start)), key_type),
            ydb.KeyBound.exclusive((series_id, utc_seconds(end)), key_type),
        )
        return self.storage.read_table(
            "telemetry_samples", columns=["timestamp_utc", "quality"], key_range=key_range,
            consume=lambda rows: [datetime.fromtimestamp(row.timestamp_utc, UTC)
                                  for row in rows if row.quality == "valid"],
        )

    def fetch_device_sample_timestamps(self, device_id: str, start: datetime, end: datetime) -> list[datetime]:
        return sorted({timestamp for series in self.list_series() if series["device_id"] == device_id
                       for timestamp in self.fetch_sample_timestamps(series["id"], start, end)})

    def sample_bounds(self) -> tuple[datetime | None, datetime | None]:
        return sample_bounds(self.storage)

    def latest_sample_time(self) -> datetime | None:
        return self.sample_bounds()[1]

    def earliest_sample_time(self) -> datetime | None:
        return self.sample_bounds()[0]

    def get_cursor(self, device_id: str, data_type: str) -> datetime | None:
        return self.telemetry.get_cursor(device_id, data_type)

    def set_app_meta(self, key: str, value: str) -> None:
        self.storage.execute("DECLARE $key AS Utf8; DECLARE $value AS Utf8; "
                             "UPSERT INTO app_meta (key,value) VALUES ($key,$value);",
                             {"$key": key, "$value": value})

    def get_app_meta(self, key: str) -> str | None:
        rows = self.storage.execute("DECLARE $key AS Utf8; SELECT value FROM app_meta WHERE key=$key;",
                                    {"$key": key})[0].rows
        return str(rows[0].value) if rows else None

    def set_report_chart_cache(self, report: Report, key: str, value: str) -> bool:
        """Replace a chart packet only while its report is still canonical.

        Reading the report and writing the bounded cache in one SerializableRW
        transaction prevents a delayed renderer from replacing a newer packet.
        Reports rendered before their first save retain the pre-save contract.
        """
        expected = json.dumps(report.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

        def write(tx: Transaction) -> bool:
            rows = tx.execute(
                "DECLARE $id AS Utf8; SELECT payload FROM reports VIEW by_id WHERE id=$id LIMIT 2;",
                {"$id": report.id},
            )[0].rows
            if len(rows) > 1:
                return False
            if rows:
                stored = Report.model_validate(json.loads(rows[0].payload)["report"])
                if json.dumps(stored.model_dump(mode="json"), sort_keys=True, separators=(",", ":")) != expected:
                    return False
            tx.execute(
                "DECLARE $key AS Utf8; DECLARE $value AS Utf8; "
                "UPSERT INTO app_meta (key,value) VALUES ($key,$value);",
                {"$key": key, "$value": value},
            )
            return True

        return self.storage.transaction(write)

    def get_app_meta_many(self, keys: list[str]) -> dict[str, str]:
        result: dict[str, str] = {}
        keys = list(dict.fromkeys(keys))
        for offset in range(0, len(keys), 128):
            rows = self.storage.execute(
                'DECLARE $keys AS List<Utf8>; SELECT key,value FROM app_meta WHERE key IN $keys;',
                {'$keys': ydb.TypedValue(keys[offset:offset+128], ydb.ListType(ydb.PrimitiveType.Utf8))},
            )[0].rows
            result.update({str(row.key): str(row.value) for row in rows})
        return result

    def report(self, report_id: str) -> Report | None:
        return self.reports.report(report_id)

    def source_revision(self) -> int:
        rows = self.storage.execute("SELECT revision FROM revisions WHERE scope='publication';")[0].rows
        return int(rows[0].revision) if rows else 0

    def save_report(
        self, report: Report, rendered_text: str, *, source_revision: int | None = None,
        job_fence: tuple[str, str, int] | None = None,
        write_fence: tuple[str, str, int] | None = None,
    ) -> None:
        for index, recommendation in enumerate(report.recommendations, start=1):
            if recommendation.id is None:
                recommendation.id = f"rec:{report.id}:{index}"
        rows = self.storage.execute(
            "DECLARE $id AS Utf8; SELECT revision FROM reports VIEW by_id WHERE id=$id;",
            {"$id": report.id},
        )[0].rows
        self.reports.save_report(report, rendered_text, expected_revision=int(rows[0].revision) if rows else 0,
                                 source_revision=source_revision, job_fence=job_fence, write_fence=write_fence)

    def prior_reports(self, before: datetime, *, limit: int = 7) -> list[Report]:
        return self.reports.prior_reports(before, limit=limit)

    def completed_reports(self, now: datetime) -> list[Report]:
        return sorted((report for report in self._all_reports()
                       if report.kind in {"daily", "weekly", "monthly", "seasonal"}
                       and report.period_end <= now and report.generated_at >= report.period_end),
                      key=lambda report: (report.generated_at, report.id))

    def _all_reports(self) -> Iterator[Report]:
        after = ""
        while True:
            rows = self.storage.execute(
                "DECLARE $after AS Utf8; SELECT id,payload FROM reports VIEW by_id "
                "WHERE id>$after ORDER BY id LIMIT 100;", {"$after": after},
            )[0].rows
            for row in rows:
                yield Report.model_validate(json.loads(row.payload)["report"])
            if len(rows) < 100:
                return
            after = str(rows[-1].id)

    def latest_report(self) -> Report | None:
        from .latest_report import latest_report

        return latest_report(self)

    def token_usage_this_month(self) -> int:
        return self.ai_usage.token_usage_this_month()

    def status(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for label, table in (("devices", "devices"), ("series", "telemetry_series"),
                             ("samples", "telemetry_samples"), ("source_events", "source_events"),
                             ("reports", "reports")):
            rows = self.storage.execute(f"SELECT COUNT(*) AS count FROM `{table}`;")[0].rows
            counts[label] = int(rows[0].count)
        pending = self.storage.execute(
            "SELECT COUNT(*) AS count FROM notification_outbox WHERE state='pending';",
        )[0].rows
        first, last = self.sample_bounds()
        return {"storage": "YDB", "schema_revision": self.get_schema_revision(), **counts,
                "pending_notifications": int(pending[0].count),
                "earliest_sample": first.isoformat() if first else None,
                "latest_sample": last.isoformat() if last else None,
                "monthly_ai_tokens": self.token_usage_this_month()}

    def list_source_events(self, start: datetime, end: datetime) -> list[SourceEvent]:
        events: list[SourceEvent] = []
        for device in self.list_devices():
            after, after_id = utc_seconds(start) - 1, ""
            while True:
                rows = self.storage.execute(
                    "DECLARE $device AS Utf8; DECLARE $start AS Int64; DECLARE $end AS Int64; "
                    "DECLARE $after AS Int64; DECLARE $id AS Utf8; SELECT timestamp_utc,id,payload "
                    "FROM source_events WHERE device_id=$device AND timestamp_utc >= $start "
                    "AND timestamp_utc < $end AND (timestamp_utc > $after OR "
                    "(timestamp_utc=$after AND id > $id)) ORDER BY timestamp_utc,id LIMIT 2000;",
                    {"$device": device["id"], "$start": utc_seconds(start), "$end": utc_seconds(end),
                     "$after": after, "$id": after_id},
                )[0].rows
                events.extend(SourceEvent.model_validate_json(row.payload) for row in rows)
                if len(rows) < 2000:
                    break
                after, after_id = rows[-1].timestamp_utc, rows[-1].id
        return sorted(events, key=lambda event: (event.timestamp_utc, event.id))

    def period_data_revision(self, start: datetime, end: datetime) -> str:
        return self.period_data_revisions([(start, end)])[(start, end)]

    def telemetry_day_revisions(
        self, windows: list[tuple[datetime, datetime]],
    ) -> dict[tuple[datetime, datetime], str]:
        from .period_revisions import telemetry_day_revisions

        return telemetry_day_revisions(self, windows)

    def period_data_revisions(
        self, windows: list[tuple[datetime, datetime]],
    ) -> dict[tuple[datetime, datetime], str]:
        from .period_revisions import period_data_revisions

        return period_data_revisions(self, windows)

    def report_for_period(self, start: datetime, end: datetime) -> Report | None:
        return self.reports.report_for_period(start, end)

    def latest_completed_daily_report_start(self, now: datetime) -> datetime | None:
        return self.reports.latest_completed_daily_report_start(now)

    def gas_input_revision(self) -> str:
        rows = self.storage.execute(
            "SELECT scope,revision FROM revisions WHERE "
            "(scope >= 'telemetry:' AND scope < 'telemetry;') OR "
            "(scope >= 'series:' AND scope < 'series;') OR "
            "(scope >= 'device:' AND scope < 'device;') OR "
            "(scope >= 'owner-gas:' AND scope < 'owner-gas;') OR "
            "(scope >= 'owner-profile:' AND scope < 'owner-profile;') OR "
            "(scope >= 'tariff:' AND scope < 'tariff;') ORDER BY scope;",
        )[0].rows
        return hashlib.sha256(encode([[row.scope, row.revision] for row in rows]).encode()).hexdigest()

    def daily_report_catalogue(
        self, start: datetime, end: datetime, *, timezone: str | None = None,
    ) -> Iterator[tuple[str, datetime]]:
        """Read small selection metadata before loading bounded historical context."""
        zone = ZoneInfo(timezone) if timezone else None
        for row in self._daily_report_rows(start, end, include_payload=False):
            left = datetime.fromtimestamp(row.period_start, UTC)
            if zone and timezone:
                day = left.astimezone(zone).date()
                if (left != midnight(day, timezone)
                        or utc_seconds(midnight(day + timedelta(days=1), timezone)) != row.period_end):
                    continue
            yield str(row.id), left

    def _daily_report_rows(self, start: datetime, end: datetime, *, include_payload: bool) -> Iterator[Any]:
        after, after_id = utc_seconds(start) - 1, ""
        columns = "id,period_start,payload" if include_payload else "id,period_start,period_end"
        while True:
            rows = self.storage.execute(
                "DECLARE $start AS Int64; DECLARE $end AS Int64; DECLARE $after AS Int64; "
                f"DECLARE $id AS Utf8; SELECT {columns} FROM reports WHERE kind='daily' "
                "AND period_start >= $start AND period_start < $end AND period_end <= $end "
                "AND (period_start > $after OR (period_start=$after AND id > $id)) ORDER BY period_start,id LIMIT 100;",
                {"$start": utc_seconds(start), "$end": utc_seconds(end), "$after": after, "$id": after_id},
            )[0].rows
            yield from rows
            if len(rows) < 100:
                return
            after, after_id = rows[-1].period_start, rows[-1].id

    def daily_reports(self, start: datetime, end: datetime, *, timezone: str | None = None) -> Iterator[Report]:
        """Stream daily reports, optionally choosing only completed exact local days."""
        zone = ZoneInfo(timezone) if timezone else None
        pending: list[Report] = []
        for row in self._daily_report_rows(start, end, include_payload=True):
            report = Report.model_validate(json.loads(row.payload)["report"])
            if zone and timezone:
                day = report.period_start.astimezone(zone).date()
                if (report.period_start != midnight(day, timezone)
                        or report.period_end != midnight(day + timedelta(days=1), timezone)
                        or report.generated_at < report.period_end):
                    continue
            if pending and pending[0].period_start != report.period_start:
                yield max(pending, key=lambda item: item.generated_at)
                pending.clear()
            pending.append(report)
        if pending:
            yield max(pending, key=lambda item: item.generated_at)

    def source_event_revision(self, end: datetime) -> str:
        digest = hashlib.sha256()
        for event in self.list_source_events(datetime(1970, 1, 1, tzinfo=UTC), end):
            values = [event.id, event.device_id, event.event_type, utc_seconds(event.timestamp_utc),
                      event.duration_seconds, json.dumps(event.details, ensure_ascii=False, sort_keys=True),
                      event.important]
            digest.update(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode())
            digest.update(b"\n")
        return f"source-events-v1:{digest.hexdigest()}"

    def legacy_period_data_revision(self, start: datetime, end: datetime) -> str:
        """Compare imported day markers before adopting a content fingerprint."""
        if end <= start:
            raise ValueError("period end must be after its start")
        rows = self.storage.execute(
            "DECLARE $first AS Utf8; DECLARE $last AS Utf8; "
            "SELECT key,value FROM app_meta WHERE key >= $first AND key <= $last ORDER BY key;",
            {"$first": f"telemetry-day:{start.astimezone(UTC).date().isoformat()}",
             "$last": f"telemetry-day:{(end - timedelta(microseconds=1)).astimezone(UTC).date().isoformat()}"},
        )[0].rows
        return hashlib.sha256(json.dumps([[row.key, row.value] for row in rows]).encode()).hexdigest()

    def upgrade_report_telemetry_revision(self, report_id: str, old_revision: str, new_revision: str) -> bool:
        return self._upgrade_report_marker(report_id, ("input_revision", "telemetry"), old_revision, new_revision)

    def upgrade_report_schedule_signature(self, report_id: str, old_signature: str, new_signature: str) -> bool:
        return self._upgrade_report_marker(report_id, ("schedule_signature",), old_signature, new_signature)

    def _upgrade_report_marker(self, report_id: str, path: tuple[str, ...], old_value: str, new_value: str) -> bool:
        original = self.report(report_id)
        if original is None:
            return False
        refreshed = original.model_copy(deep=True)
        context = refreshed.context
        for key in path[:-1]:
            child = context.get(key)
            if not isinstance(child, dict):
                return False
            context = child
        if context.get(path[-1]) != old_value:
            return False
        context[path[-1]] = new_value
        return self.reports.replace_context(original, refreshed,
                                            f"report-marker-upgrade:{report_id}:{':'.join(path)}", old_value)

    def seed_source_event_report_baselines(self, *, batch_size: int | None = None) -> int:
        completion = "source-event-report-baselines:v1:complete"
        if self.get_app_meta(completion) == "1":
            return 0
        source_revision = self.source_revision()
        cursor = json.loads(self.get_app_meta(completion + ":cursor") or "[-1,\"\"]")
        after, after_id, count = int(cursor[0]), str(cursor[1]), 0
        if batch_size is not None and not 1 <= batch_size <= 100:
            raise ValueError("invalid baseline batch size")
        revisions: dict[int, str] = {}
        while True:
            rows = self.storage.execute(
                "DECLARE $after AS Int64; DECLARE $id AS Utf8; SELECT id,period_end FROM reports "
                "WHERE period_end > $after OR (period_end=$after AND id > $id) "
                f"ORDER BY period_end,id LIMIT {batch_size or 100};", {"$after": after, "$id": after_id},
            )[0].rows
            for row in rows:
                key = f"source-event-report-baseline:v1:{row.id}"
                if self.get_app_meta(key) is not None:
                    continue
                end = int(row.period_end)
                if end not in revisions:
                    revisions[end] = self.source_event_revision(datetime.fromtimestamp(end, UTC))
                value = revisions[end]

                def write(tx: Transaction, key: str = key, value: str = value) -> None:
                    current = tx.execute("SELECT revision FROM revisions WHERE scope='publication';")[0].rows
                    if (int(current[0].revision) if current else 0) != source_revision:
                        raise ValueError("inputs changed during baseline initialization")
                    existing = tx.execute(
                        "DECLARE $key AS Utf8; SELECT key FROM app_meta WHERE key=$key;", {"$key": key},
                    )[0].rows
                    if not existing:
                        tx.execute(
                            "DECLARE $key AS Utf8; DECLARE $value AS Utf8; "
                            "UPSERT INTO app_meta (key,value) VALUES ($key,$value);",
                            {"$key": key, "$value": value},
                        )
                self.storage.transaction(write)
                count += 1
            if len(rows) < (batch_size or 100):
                break
            after, after_id = int(rows[-1].period_end), str(rows[-1].id)
            if batch_size is not None:
                self.set_app_meta(completion + ":cursor", json.dumps([after, after_id]))
                return count
        self.set_app_meta(completion, "1")
        return count
