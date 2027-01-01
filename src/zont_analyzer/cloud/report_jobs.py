"""Fenced, resumable cloud report jobs with bounded archive collection."""

from __future__ import annotations

import calendar
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import date as calendar_date
from typing import Any, Literal

import httpx
from openai import OpenAI
from pydantic import BaseModel, ConfigDict, Field, model_validator

from zont_analyzer.adapters.openai.provider import (
    AI_POST_REQUEST_RESERVE_SECONDS,
    ANALYSIS_PACKET_MAX_BYTES,
    OPENAI_REQUEST_TIMEOUT_SECONDS,
    PROMPT_VERSION,
    SCHEMA_VERSION,
    AIRequestDeferred,
    AIRequestPending,
    OpenAIAnalyst,
)
from zont_analyzer.adapters.ydb.jobs import JobLease, JobLeaseRepository
from zont_analyzer.adapters.zont_readonly import ZontReadOnlyClient
from zont_analyzer.application.analysis import AI_UNAVAILABLE_NOTE
from zont_analyzer.application.collection import CollectionService
from zont_analyzer.cloud.egress import ReportTransport
from zont_analyzer.cloud.heavy_work import HeavyWorkLease
from zont_analyzer.cloud.limits import DEFAULT_LONG_JOB_SECONDS, MAX_LONG_JOB_SECONDS
from zont_analyzer.domain import Report
from zont_analyzer.domain.periods import Period as CalendarPeriod
from zont_analyzer.observability import span
from zont_analyzer.runtime import Runtime, build_runtime

MIN_AI_SECONDS = OPENAI_REQUEST_TIMEOUT_SECONDS + AI_POST_REQUEST_RESERVE_SECONDS
MIN_COLLECTION_SECONDS = 20
logger = logging.getLogger(__name__)


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _canonical_digest(value: Any) -> bytes:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).digest()


class ReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["daily", "weekly", "monthly"]
    date: str | None = None
    year: int | None = Field(default=None, ge=2000, le=2100)
    week: int | None = Field(default=None, ge=1, le=53)
    month: int | None = Field(default=None, ge=1, le=12)
    max_requests: int = Field(default=4, ge=1, le=8)
    use_ai: bool = True
    refresh: bool = False

    @model_validator(mode="after")
    def period_fields(self) -> ReportRequest:
        if self.kind == "daily":
            if self.date is None or any(value is not None for value in (self.year, self.week, self.month)):
                raise ValueError("daily requires only date")
            if len(self.date) != 10 or calendar_date.fromisoformat(self.date).isoformat() != self.date:
                raise ValueError("daily date must be YYYY-MM-DD")
        elif self.kind == "weekly":
            if self.year is None or self.week is None or self.date is not None or self.month is not None:
                raise ValueError("weekly requires only year and week")
            calendar_date.fromisocalendar(self.year, self.week, 1)
        elif (self.year is None or self.month is None or self.date is not None or self.week is not None):
            raise ValueError("monthly requires only year and month")
        return self

    def selected_date(self) -> calendar_date:
        if self.kind == "daily":
            assert self.date is not None
            return calendar_date.fromisoformat(self.date)
        assert self.year is not None
        if self.kind == "weekly":
            assert self.week is not None
            return calendar_date.fromisocalendar(self.year, self.week, 1)
        assert self.month is not None
        return calendar_date(self.year, self.month, 1)


@dataclass(frozen=True)
class Period:
    kind: str
    start: datetime
    end: datetime
    job_key: str


@dataclass(frozen=True)
class ScheduledRequest:
    period: CalendarPeriod
    use_ai: bool
    max_requests: int = 4
    refresh: bool = True

    @property
    def kind(self) -> str:
        return self.period.kind


class ReportJobRunner:
    """One invocation owns at most one phase and never starts work after its deadline."""

    def __init__(
        self, runtime: Runtime, *,
        client_factory: Callable[[], ZontReadOnlyClient] | None = None,
        jobs: JobLeaseRepository | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        publish: bool = True,
    ) -> None:
        self.runtime = runtime
        self.client_factory = client_factory or self._live_client
        self.jobs = jobs or runtime.db.jobs
        self.now, self.monotonic = now, monotonic
        self.publish = publish

    def period(self, request: ReportRequest) -> Period:
        service = self.runtime.analysis(no_ai=True)
        selected = request.selected_date()
        start, _ = service.local_day_window(selected)
        if request.kind == "daily":
            _, end = service.local_day_window(selected)
        elif request.kind == "weekly":
            _, end = service.local_day_window(selected + timedelta(days=6))
        else:
            assert request.month is not None and request.year is not None
            last_day = calendar.monthrange(request.year, request.month)[1]
            _, end = service.local_day_window(calendar_date(request.year, request.month, last_day))
        mode = "ai" if request.use_ai else "deterministic"
        key = f"report:{request.kind}:{int(start.timestamp())}:{int(end.timestamp())}:{mode}:report-v2"
        return Period(request.kind, start, end, key)

    def run(
        self, payload: dict[str, Any], *, timeout_seconds: float = DEFAULT_LONG_JOB_SECONDS,
    ) -> dict[str, Any]:
        request = ReportRequest.model_validate(payload)
        return self._run(request, self.period(request), timeout_seconds=timeout_seconds)

    def run_scheduled(
        self, period: CalendarPeriod, *, use_ai: bool,
        timeout_seconds: float = DEFAULT_LONG_JOB_SECONDS,
    ) -> dict[str, Any]:
        key = f"scheduled:{period.kind}:{int(period.start.timestamp())}:{int(period.observed_end.timestamp())}:v1"
        return self._run(ScheduledRequest(
            period, use_ai, max_requests=self.runtime.config.scheduler.max_requests_per_sync,
        ),
                         Period(period.kind, period.start, period.observed_end, key),
                         timeout_seconds=timeout_seconds)

    def _run(
        self, request: ReportRequest | ScheduledRequest, period: Period, *, timeout_seconds: float,
    ) -> dict[str, Any]:
        if not 1 <= timeout_seconds <= MAX_LONG_JOB_SECONDS:
            raise ValueError("invalid report timeout")
        reference = self.now().astimezone(UTC)
        due = period.end + (timedelta(minutes=self.runtime.config.pilot.daily_report_delay_minutes)
                            if request.kind == "daily" else timedelta())
        if reference < due:
            return {"status": "not_due", "job_key": period.job_key, "due_at": due.isoformat()}
        imported = self._imported_artifact(period, refresh=request.refresh)
        if imported is not None:
            if imported.get("status") == "stored_imported":
                self._publish(imported)
            return imported
        deadline = self.monotonic() + timeout_seconds - 5
        owner = str(uuid.uuid4())
        lease = self.jobs.acquire(period.job_key, owner, math.ceil(timeout_seconds) + 30)
        if lease is None:
            existing = self.jobs.get(period.job_key)
            if existing is not None and existing.state == "done":
                checkpoint = self._checkpoint(existing)
                fingerprint, _revision = self._input_state(request)
                report_id = checkpoint.get("report_id")
                report_exists = isinstance(report_id, str) and self.runtime.db.report(report_id) is not None
                if (checkpoint.get("input_fingerprint") == fingerprint
                        and report_exists):
                    result = {"status": "done", "job_key": period.job_key,
                              "report_id": report_id, "reused": True}
                    self._publish(result)
                    return result
                lease = self.jobs.reopen_completed(
                    period.job_key, owner, math.ceil(timeout_seconds) + 30,
                    existing.checkpoint, fingerprint, force=not report_exists,
                )
            if lease is None:
                return {"status": "busy", "job_key": period.job_key}
        try:
            report_id = self.runtime.analysis(no_ai=True).report_id_for(period.kind, period.start)
            write = self.jobs.acquire("report-write:" + report_id, owner, math.ceil(timeout_seconds) + 30)
            if write is None:
                return {"status": "busy", "job_key": period.job_key}
            try:
                self._write_fence = (write.job_key, write.owner, write.attempt)
                try:
                    return self._advance(request, period, lease, deadline)
                except AIRequestDeferred as exc:
                    if exc.packet is not None:
                        checkpoint = self._checkpoint(self.jobs.get(period.job_key) or lease)
                        fingerprint, revision = self._input_state(request)
                        if (checkpoint.get("input_fingerprint") == fingerprint
                                and checkpoint.get("source_revision") == revision):
                            self._save_checkpoint(lease, {
                                "phase": "analyze", "prepared_ai_packet": exc.packet,
                                "input_fingerprint": fingerprint, "source_revision": revision,
                            })
                    return {"status": "pending", "phase": "analyze",
                            "job_key": period.job_key, "reason": "insufficient_time"}
                except AIRequestPending as exc:
                    return {"status": "reconciliation_required", "phase": "analyze",
                            "job_key": period.job_key, "request_key": exc.request_key,
                            "request_status": exc.status}
            finally:
                self.jobs.release(write.job_key, owner, write.attempt)
        finally:
            # A killed child cannot run this; the lease then expires and a later
            # invocation resumes from durable coverage and the last checkpoint.
            self.jobs.release(period.job_key, owner, lease.attempt)

    @staticmethod
    def _checkpoint(lease: JobLease) -> dict[str, Any]:
        if not lease.checkpoint:
            return {"phase": "collect"}
        value = json.loads(lease.checkpoint)
        if not isinstance(value, dict) or value.get("phase") not in {"collect", "analyze", "saved"}:
            raise ValueError("invalid report job checkpoint")
        return value

    def _save_checkpoint(self, lease: JobLease, value: dict[str, Any]) -> None:
        if not self.jobs.checkpoint(lease.job_key, lease.owner, lease.attempt, json.dumps(value, sort_keys=True)):
            raise RuntimeError("report job ownership expired")

    def _imported_artifact(self, period: Period, *, refresh: bool) -> dict[str, Any] | None:
        """Return an exact imported artifact; it makes no claim about current inputs."""
        def read(tx: Any) -> dict[str, Any] | None:
            metadata = tx.execute(
                "SELECT name,value FROM metadata WHERE name IN ('sqlite_import_state','sqlite_import_sha256');"
            )[0].rows
            values = {_text(row.name): _text(row.value) for row in metadata}
            try:
                state = json.loads(values.get("sqlite_import_state", "null"))
            except (TypeError, ValueError):
                return None
            if not isinstance(state, dict):
                return None
            if state.get("state") == "running":
                return {"status": "import_in_progress", "job_key": period.job_key}
            digest = state.get("source_sha256")
            if (refresh or state.get("state") != "complete" or not isinstance(digest, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    or digest != values.get("sqlite_import_sha256")):
                return None
            rows = tx.execute(
                "DECLARE $kind AS Utf8; DECLARE $start AS Int64; DECLARE $end AS Int64; "
                "SELECT kind,period_start,period_end,algorithm_version,id,payload FROM reports "
                "WHERE kind=$kind AND period_start=$start AND period_end=$end LIMIT 2;",
                {"$kind": period.kind, "$start": int(period.start.timestamp()),
                 "$end": int(period.end.timestamp())},
            )[0].rows
            if len(rows) != 1:
                return None
            row = rows[0]
            report_id = _text(row.id)
            manifest_rows = tx.execute(
                "DECLARE $key AS Utf8; SELECT target_table,target_key,checksum,payload "
                "FROM migration_records WHERE source_table='reports' AND source_key=$key;",
                {"$key": json.dumps([report_id], separators=(",", ":"))},
            )[0].rows
            if len(manifest_rows) != 1:
                return None
            manifest = manifest_rows[0]
            target_key = {"kind": _text(row.kind), "period_start": int(row.period_start),
                          "period_end": int(row.period_end), "algorithm_version": _text(row.algorithm_version)}
            if _text(manifest.target_table) != "reports":
                return None
            try:
                source = json.loads(_text(manifest.payload))
                target = json.loads(_text(manifest.target_key))
                saved = json.loads(_text(row.payload))
                if not isinstance(source, dict) or not isinstance(saved, dict):
                    return None
                source_report = json.loads(source["canonical_json"])
                stored_report = saved["report"]
                report = Report.model_validate(stored_report)
                same_content = _canonical_digest(source_report) == _canonical_digest(stored_report)
                valid_source = _canonical_digest(source).hex() == _text(manifest.checksum)
            except (TypeError, ValueError, KeyError):
                return None
            if (source.get("id") != report_id or target != target_key
                    or report.id != report_id or report.kind != period.kind
                    or report.period_start.astimezone(UTC) != period.start
                    or report.period_end.astimezone(UTC) != period.end
                    or not re.fullmatch(r"[0-9a-f]{64}", _text(manifest.checksum))):
                return None
            if not same_content or not valid_source:
                return None
            return {"status": "stored_imported", "job_key": period.job_key,
                    "report_id": report_id, "ai_used": report.ai_used,
                    "reused": True, "freshness": "unverified"}

        return self.runtime.db.storage.transaction(read)

    def _input_state(self, request: ReportRequest | ScheduledRequest | None = None) -> tuple[str, int]:
        """Snapshot sources and any report facts used as aggregation inputs.

        Publication itself is not an input. Completed daily reports are inputs
        to long seasons, however, and their deterministic repair may change no
        telemetry revision. Include exactly those facts in all job-cache and
        saved-checkpoint comparisons, as well as in the pre-analysis snapshot.
        """
        def read(tx: Any) -> tuple[list[tuple[str, int]], int]:
            rows = tx.execute("SELECT scope,revision FROM revisions ORDER BY scope;")[0].rows
            scopes = [(str(row.scope), int(row.revision)) for row in rows]
            publication = next((revision for scope, revision in scopes if scope == "publication"), 0)
            return [(scope, revision) for scope, revision in scopes if scope != "publication"], publication

        sources, publication = self.runtime.db.storage.transaction(read)
        config = self.runtime.config.model_dump(mode="json")
        inputs = {"sources": sources, "config": config,
                  "prompt_version": PROMPT_VERSION, "schema_version": SCHEMA_VERSION}
        if isinstance(request, ScheduledRequest):
            from zont_analyzer.application.period_schedule import seasonal_daily_signature

            daily_signature = seasonal_daily_signature(self.runtime.analysis(no_ai=True), request.period)
            if daily_signature is not None:
                inputs["daily_facts"] = daily_signature
        encoded = json.dumps(inputs,
                             sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest(), publication

    def _advance(
        self, request: ReportRequest | ScheduledRequest, period: Period, lease: JobLease, deadline: float,
    ) -> dict[str, Any]:
        checkpoint = self._checkpoint(lease)
        phase = checkpoint["phase"]
        if phase == "analyze" and "prepared_ai_packet" in checkpoint:
            # Older workers can ignore this optional handoff and redo analysis.
            phase = "ai_prepare"
        if phase == "saved":
            report_id = checkpoint.get("report_id")
            fingerprint, _revision = self._input_state(request)
            if (checkpoint.get("input_fingerprint") == fingerprint and isinstance(report_id, str)
                    and self.runtime.db.report(report_id) is not None):
                return self._complete(lease, report_id, checkpoint.get("ai_used"))
            phase = "analyze"
        if phase == "collect":
            if deadline - self.monotonic() < MIN_COLLECTION_SECONDS:
                return {"status": "pending", "phase": "collect", "job_key": period.job_key}
            with contextlib.closing(self.client_factory()) as client:
                if not self.runtime.db.list_devices():
                    self.runtime.db.save_devices(client.discover_devices())
                result = CollectionService(self.runtime.db, client, self.runtime.config).ensure_period(
                    period.start, period.end, now=self.now(), max_requests=request.max_requests,
                    deadline=deadline, monotonic=self.monotonic,
                )
            if not result["complete"]:
                self._save_checkpoint(lease, {"phase": "collect", "last_collection": result})
                return {"status": "pending", "phase": "collect", "job_key": period.job_key,
                        "collection": result}
            self._save_checkpoint(lease, {"phase": "analyze", "last_collection": result})
            return {"status": "pending", "phase": "analyze", "job_key": period.job_key,
                    "collection": result}
        from zont_analyzer.application.ai_settings import AISettingsStore

        ai_unavailable = checkpoint.get("ai_unavailable") is True
        try_ai = request.use_ai and not ai_unavailable
        ai_enabled = AISettingsStore(self.runtime.db, self.runtime.config).effective_config().openai.enabled
        if phase == "ai_prepare":
            fingerprint, _revision = self._input_state(request)
            if (not try_ai or not ai_enabled
                    or checkpoint.get("input_fingerprint") != fingerprint):
                self._save_checkpoint(lease, {"phase": "analyze"})
                return {"status": "pending", "phase": "analyze", "job_key": period.job_key,
                        "reason": "inputs_changed"}
            packet = checkpoint.get("prepared_ai_packet")
            packet_period = packet.get("period") if isinstance(packet, dict) else None
            if (not isinstance(packet, dict)
                    or len(json.dumps(packet, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":"), allow_nan=False).encode()) > ANALYSIS_PACKET_MAX_BYTES
                    or not isinstance(packet_period, dict)
                    or packet_period.get("kind") != period.kind
                    or packet_period.get("start") != period.start.isoformat()
                    or packet_period.get("end") != period.end.isoformat()):
                raise ValueError("invalid prepared AI packet")
        if deadline - self.monotonic() < (MIN_AI_SECONDS if try_ai and ai_enabled else MIN_COLLECTION_SECONDS):
            return {"status": "pending", "phase": "analyze", "job_key": period.job_key}
        fingerprint, source_revision = self._input_state(request)
        if phase == "ai_prepare" and checkpoint.get("input_fingerprint") != fingerprint:
            self._save_checkpoint(lease, {"phase": "analyze"})
            return {"status": "pending", "phase": "analyze", "job_key": period.job_key,
                    "reason": "inputs_changed"}
        if phase != "ai_prepare":
            self._save_checkpoint(lease, {
                "phase": "analyze", "input_fingerprint": fingerprint, "source_revision": source_revision,
                **({"ai_unavailable": True} if ai_unavailable else {}),
            })
        with contextlib.ExitStack() as stack:
            stack.enter_context(span("zont_analysis"))
            service = self.runtime.analysis(no_ai=not try_ai,
                                            job_fence=(lease.job_key, lease.owner, lease.attempt))
            service.report_write_fence = self._write_fence
            service.allow_unresolved_ai = isinstance(request, ScheduledRequest)
            if try_ai and service.config.openai.enabled:
                if not isinstance(service.analyst, OpenAIAnalyst):
                    raise RuntimeError("OpenAI is enabled but no API key is configured")
                if os.environ.get("CLOUD_OPENAI_ACCESS_CONFIRMED") != "true":
                    raise PermissionError("OpenAI access conditions are not confirmed")
                service.analyst.dispatch_deadline = deadline
                transport = ReportTransport()
                http_client = stack.enter_context(httpx.Client(
                    transport=transport, follow_redirects=False, trust_env=False,
                    timeout=OPENAI_REQUEST_TIMEOUT_SECONDS,
                ))
                api_key = self.runtime.loaded.secrets.openai_api_key
                assert api_key is not None
                service.analyst.client = OpenAI(
                    api_key=api_key.get_secret_value(), max_retries=0,
                    timeout=OPENAI_REQUEST_TIMEOUT_SECONDS,
                    http_client=http_client,
                )
            if phase == "ai_prepare":
                assert isinstance(service.analyst, OpenAIAnalyst)
                assert isinstance(packet, dict)
                # Other report saves advance publication between invocations.
                # Validate source inputs here; the rebuilt exact packet and the
                # normal save fence still guard the final report.
                # Populate the existing exact-request cache in its own invocation.
                # The next facts pass can reuse it even with little AI time left.
                try:
                    service.analyst.analyze(packet)
                except RuntimeError as exc:
                    if isinstance(exc, AIRequestDeferred) or not isinstance(request, ScheduledRequest):
                        raise
                    logger.warning("Prepared OpenAI analysis unavailable: %s", type(exc).__name__)
                    self._save_checkpoint(lease, {"phase": "analyze", "ai_unavailable": True})
                    return {"status": "pending", "phase": "analyze", "job_key": period.job_key,
                            "reason": "ai_unavailable"}
                self._save_checkpoint(lease, {"phase": "analyze"})
                return {"status": "pending", "phase": "analyze", "job_key": period.job_key,
                        "reason": "ai_prepared"}
            if isinstance(request, ScheduledRequest):
                from zont_analyzer.application.period_schedule import schedule_signature, seasonal_daily_signature
                from zont_analyzer.application.reasoning_context import reuse_ai_interpretation
                from zont_analyzer.reports import render_text

                previous = self.runtime.db.report(service.report_id_for(period.kind, period.start))
                # A retry after a committed save must never buy the same period again.
                use_ai = try_ai and (previous is None or (
                    period.kind == "seasonal" and previous.period_end < period.end
                ))
                report = service.analyze_period(request.period, use_ai=use_ai, persist=False)
                if (previous is not None and previous.ai_used and not use_ai
                        and previous.context.get("recommendation_policy")
                        == report.context.get("recommendation_policy")):
                    report = reuse_ai_interpretation(previous, report)
                if ai_unavailable and not report.ai_used:
                    report.summary = f"{report.summary} {AI_UNAVAILABLE_NOTE}"
                if period.kind != "daily":
                    report.context["schedule_signature"] = schedule_signature(service, request.period)
                daily_signature = seasonal_daily_signature(service, request.period)
                if daily_signature is not None:
                    report.context["scheduler_daily_signature"] = daily_signature
                self.runtime.db.save_report(
                    report, render_text(report), source_revision=source_revision,
                    job_fence=(lease.job_key, lease.owner, lease.attempt), write_fence=self._write_fence,
                )
            elif request.kind == "daily":
                report = service.analyze_daily(request.selected_date(), use_ai=request.use_ai)
            elif request.kind == "weekly":
                assert request.year is not None and request.week is not None
                report = service.analyze_week(request.year, request.week, use_ai=request.use_ai)
            else:
                assert request.year is not None and request.month is not None
                report = service.analyze_month(request.year, request.month, use_ai=request.use_ai)
        # ReportRepository committed this checkpoint atomically with the report.
        from zont_analyzer.cloud.monitoring import report_metrics

        report_metrics(report)
        return self._complete(lease, report.id, report.ai_used)

    def _complete(self, lease: JobLease, report_id: str, ai_used: bool | None) -> dict[str, Any]:
        result: dict[str, Any] = {"status": "done", "job_key": lease.job_key, "report_id": report_id,
                                  "ai_used": ai_used, "reused": False}
        # The report and checkpoint already exist; retries resume publication.
        self._publish(result)
        if not self.jobs.complete(lease.job_key, lease.owner, lease.attempt):
            raise RuntimeError("report job ownership expired")
        return result

    def _publish(self, result: dict[str, Any]) -> None:
        if self.publish and os.environ.get("CLOUD_PUBLICATION_BUCKET"):
            from zont_analyzer.application.publication import publish_reports

            result["publication"] = publish_reports(self.runtime)

    def _live_client(self) -> ZontReadOnlyClient:
        token = self.runtime.loaded.secrets.zont_token
        email = self.runtime.config.zont.client_email
        if token is None or not email:
            raise RuntimeError("ZONT read credentials are required")
        return ZontReadOnlyClient(
            token=token.get_secret_value(), client_email=email,
            base_url=self.runtime.config.zont.base_url,
            timeout=min(self.runtime.config.zont.request_timeout_seconds, 10),
            transport=ReportTransport(),
        )


@span("zont_report")
def execute(
    payload: dict[str, Any], *, timeout_seconds: float = DEFAULT_LONG_JOB_SECONDS,
) -> dict[str, Any]:
    if not 1 <= timeout_seconds <= MAX_LONG_JOB_SECONDS:
        raise ValueError("invalid report timeout")
    started = time.monotonic()
    deadline = started + timeout_seconds
    runtime = build_runtime(None, None)
    heavy = None
    try:
        remaining = deadline - time.monotonic()
        if remaining < 1:
            raise TimeoutError("report startup exhausted invocation budget")
        heavy = HeavyWorkLease.acquire(runtime, deadline=deadline)
        if heavy is None:
            return {"status": "busy"}
        remaining = deadline - time.monotonic()
        if remaining < 1:
            return {"status": "busy"}
        return ReportJobRunner(runtime).run(payload, timeout_seconds=remaining)
    finally:
        try:
            if heavy is not None:
                heavy.release()
        finally:
            runtime.db.close()
