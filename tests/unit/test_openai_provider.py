import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from zont_analyzer.adapters.openai.provider import (
    ANALYSIS_PACKET_MAX_BYTES,
    _StructuredAnalysisResult,
    _StructuredRecommendation,
    _validate_structured_result,
    analysis_packet,
)
from zont_analyzer.domain import DetectedEvent, MetricValue


def test_seasonal_packet_preserves_months_and_one_gas_total_without_chart_series() -> None:
    money = {"amounts": [{"amount": "4.80", "currency": "RUB"}], "slices": [{"source": "fixture"}] * 500}
    months = {"months": [{"month": "2026-01", "room_c": 20, "gas_volume_m3": 3, "gas_cost": money},
                         {"month": "2026-02", "gas_volume_m3": 0, "gas_cost": {"amounts": []}}],
              "gas_total": {"volume_m3": 3, "cost": money}}
    context = {"seasonal_months": months, "seasonal_overview": {"days": [{"x": "x" * 1000}] * 100}}
    packet = analysis_packet(quality={}, metrics=[], events=[], period={"kind": "seasonal"}, context=context)
    result = packet["control_context"]["seasonal_months"]
    assert result["months"][0]["gas_cost"] == result["gas_total"]["cost"] == {"amounts": money["amounts"]}
    assert [row["gas_volume_m3"] for row in result["months"]] == [3, 0]
    assert "slices" in money
    assert "seasonal_overview" not in json.dumps(packet)
    enriched = {**context, "calendar_season_comparisons": [{"days": "x" * 100_000}], "boiler_heating": {"known": 168}}
    assert analysis_packet(quality={}, metrics=[], events=[], period={"kind": "seasonal"}, context=enriched) == packet


def _recommendation(*, action: str) -> _StructuredRecommendation:
    return _StructuredRecommendation(
        title="Проверить состояние",
        category="observe_only",
        priority="low",
        confidence=0.8,
        evidence_metric_ids=["metric:1"],
        evidence_event_ids=[],
        hypothesis="Нужна дополнительная проверка.",
        suggested_manual_action=action,
        expected_effect="Будет собрана дополнительная информация.",
        observation_period_days=1,
    )


def test_semantic_recommendation_text_is_not_filtered() -> None:
    parsed = _StructuredAnalysisResult(
        summary="Валидная AI-интерпретация.",
        recommendations=[
            _recommendation(action="Изменить сервисную калибровку."),
            _recommendation(action="Наблюдать показания в течение суток."),
        ],
    )

    result = _validate_structured_result(parsed)

    assert result.summary == "Валидная AI-интерпретация."
    assert [item.suggested_manual_action for item in result.recommendations] == [
        "Изменить сервисную калибровку.",
        "Наблюдать показания в течение суток.",
    ]


def test_unknown_evidence_ids_are_not_filtered() -> None:
    parsed = _StructuredAnalysisResult(
        summary="Валидная AI-интерпретация.",
        recommendations=[
            _recommendation(action="Проверить неизвестную метрику."),
            _recommendation(action="Наблюдать показания в течение суток."),
        ],
    )
    parsed.recommendations[0].evidence_metric_ids = ["metric:unknown"]
    result = _validate_structured_result(parsed)

    assert result.summary == "Валидная AI-интерпретация."
    assert [item.suggested_manual_action for item in result.recommendations] == [
        "Проверить неизвестную метрику.",
        "Наблюдать показания в течение суток.",
    ]


def _metric(index: int) -> MetricValue:
    return MetricValue(id=f"metric:{index:04d}", name="Показатель", value=float(index), unit="C")


def _event(index: int) -> DetectedEvent:
    at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=index)
    return DetectedEvent(id=f"event:{index:04d}", kind="test", started_at=at)


def _window(index: int) -> dict[str, object]:
    start = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=index)
    return {
        "id": f"evidence:hour:{index:04d}",
        "started_at": start.isoformat(),
        "ended_at": (start + timedelta(hours=1)).isoformat(),
        "timezone": "Europe/Samara",
        "signals": {
            "control": {
                "mean": 21.0,
                "coverage_pct": 100.0,
                "sample_count": 60,
                "source": "observed",
            }
        },
        "facts": {"room_error": {"mean": 0.2, "coverage_pct": 100.0, "sample_count": 60, "source": "derived"}},
    }


def test_analysis_packet_is_hard_bounded_deterministic_and_preserves_temporal_windows() -> None:
    context = {
        "temporal_evidence": {
            "algorithm_version": "heating-evidence-v1",
            "period_start": "2026-01-01T00:00:00+00:00",
            "period_end": "2026-02-01T00:00:00+00:00",
            "timezone": "Europe/Samara",
            "signals": {"control": {"identity": "zont:a:b:c", "source": "observed"}},
            "windows": [_window(index) for index in range(120)],
        },
        "dhw_interaction": {"very_large_legacy_context": "x" * 100_000},
        "reliability": {"very_large_legacy_context": "y" * 100_000},
    }
    before = copy.deepcopy(context)
    kwargs = {
        "quality": {"score": 0.9, "raw": "q" * 10_000},
        "metrics": [_metric(index) for index in range(300)],
        "events": [_event(index) for index in range(300)],
        "period": {"kind": "monthly", "start": "2026-01-01", "end": "2026-02-01"},
        "context": context,
        "recommendation_feedback": [{"recommendation_id": str(index), "owner_note": "z" * 500} for index in range(300)],
    }

    first = analysis_packet(**kwargs)
    second = analysis_packet(**kwargs)
    encoded = json.dumps(first, ensure_ascii=False, sort_keys=True).encode("utf-8")

    assert len(encoded) <= ANALYSIS_PACKET_MAX_BYTES
    assert first["provenance"]["truncation"]["serialized_bytes"] == len(
        json.dumps(first, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    assert first == second
    assert context == before
    windows = first["control_context"]["temporal_evidence"]["windows"]
    assert windows
    assert all("id" in window and "started_at" in window and "signals" in window for window in windows)
    assert first["control_context"]["temporal_evidence"]["signals"]["control"]["source"] == "observed"
    assert first["provenance"]["truncation"]["omitted"]
    assert first["provenance"]["metrics"]["epistemic_level"] == "derived"
    assert first["provenance"]["control_context"]["epistemic_level"] == "context"


def test_analysis_packet_keeps_unicode_strings_whole_and_accounts_for_oversized_window() -> None:
    huge_window = _window(1)
    huge_window["note"] = "ёж" * 40_000
    packet = analysis_packet(
        quality={"score": 1.0},
        metrics=[],
        events=[],
        period={"kind": "daily"},
        context={"temporal_evidence": {"timezone": "Europe/Samara", "windows": [huge_window]}},
    )

    assert packet["control_context"]["temporal_evidence"]["windows"] == []
    omitted = packet["provenance"]["truncation"]["omitted"]["temporal_evidence.windows"]
    assert omitted["items"] == 1
    assert omitted["serialized_bytes"] > ANALYSIS_PACKET_MAX_BYTES


def test_analysis_packet_prioritizes_critical_and_stage_two_context_events() -> None:
    events = [_event(index) for index in range(1_000)]
    for event in events:
        event.details["context"] = "x" * 300
    events[-1].kind = "dhw_episode"
    events[-2].severity = "critical"

    packet = analysis_packet(
        quality={"score": 1.0},
        metrics=[],
        events=events,
        period={"kind": "monthly"},
    )

    retained_ids = {event["id"] for event in packet["events"]}
    assert {events[-1].id, events[-2].id} <= retained_ids


def test_analysis_packet_preserves_complete_evidence_dto_when_it_fits() -> None:
    evidence = {
        "algorithm_version": "heating-evidence-v1",
        "period_start": "2026-01-01T00:00:00+00:00",
        "period_end": "2026-01-02T00:00:00+00:00",
        "timezone": "Europe/Samara",
        "capability_profile": "unknown",
        "signals": {"control": {"identity": "zont/a", "origin": "observed", "provenance": "zont"}},
        "windows": [_window(1)],
        "metrics": [{"id": "metric:cycles", "name": "Cycles", "value": 1.0, "unit": "1/h", "source": "derived"}],
        "quality": {"control": {"coverage_pct": 90.0, "sample_count": 30, "source": "observed"}},
        "exclusions": {"dhw": 12.0},
        "exclusion_windows": [
            {
                "id": "exclude:1",
                "started_at": "2026-01-01T01:00:00+00:00",
                "ended_at": "2026-01-01T02:00:00+00:00",
                "reason": "dhw",
                "source": "derived",
            }
        ],
        "state_source": "state:z3k",
        "unknowns": ["return temperature unavailable"],
        "future_extension": {"epistemic_level": "inferred", "reason": "kept if it fits"},
    }

    packet = analysis_packet(
        quality={"score": 1.0}, metrics=[], events=[], period={"kind": "daily"}, context={"temporal_evidence": evidence}
    )

    assert packet["control_context"]["temporal_evidence"] == evidence
    assert packet["provenance"]["truncation"]["omitted"] == {}


def test_analysis_packet_distinguishes_derived_house_context_from_owner_feedback() -> None:
    packet = analysis_packet(
        quality={"score": 1.0},
        metrics=[],
        events=[],
        period={"kind": "daily"},
        context={"house_context": {"room_temperature_median": 21.2, "owner_note": "Вечером были дома."}},
        recommendation_feedback=[{"recommendation_id": "r:1", "status": "applied", "owner_note": "Проверено."}],
    )

    assert packet["provenance"]["house_context"]["epistemic_level"] == "derived"
    assert packet["provenance"]["recommendation_feedback"]["epistemic_level"] == "owner_confirmed"
    assert packet["control_context"]["house_context"]["room_temperature_median"] == 21.2


def test_packet_shares_budget_between_dhw_dynamics_and_aggregate_metrics() -> None:
    events = [_event(index) for index in range(12)]
    for event in events:
        event.kind = "dhw_reheat_episode"
        event.details = {"facts": {"temperature_samples_description": "x" * 2_000}}
    metrics = [MetricValue(id=f"metric:{index:03}", name="temperature", value=index, unit="°C") for index in range(44)]
    packet = analysis_packet(
        quality={"score": 1.0}, metrics=metrics, events=events, period={"kind": "daily"},
        context={"temporal_evidence": {"windows": [_window(1)], "provenance_note": "x" * 42_000}},
    )
    assert any(event["kind"] == "dhw_reheat_episode" for event in packet["events"])
    assert len(packet["metrics"]) == len(metrics)
    assert packet["provenance"]["truncation"]["omitted"]["events"]["items"] > 0
    assert packet["provenance"]["truncation"]["serialized_bytes"] <= ANALYSIS_PACKET_MAX_BYTES


def test_saturated_month_keeps_complete_outages_before_repeated_dhw_events() -> None:
    events = [_event(index) for index in range(200)]
    for event in events:
        event.kind = "dhw_reheat_episode"
        event.details = {"facts": {"episode_description": "x" * 2_000}}
    critical = _event(201)
    critical.severity = "critical"
    events.append(critical)
    outages = []
    for index, kind in enumerate(("main_power_outage", "boiler_connection_loss", "zont_connection_loss"), 202):
        event = _event(index)
        event.kind = kind
        event.ended_at = event.started_at + timedelta(hours=3)
        event.details = {
            "duration_seconds": 10_800,
            "service_impact": "unknown" if kind != "main_power_outage" else "confirmed_service_failure",
            "source_event_ids": [f"source:{kind}:lost", f"source:{kind}:restored"],
        }
        outages.append(event)
    events.extend(outages)
    metrics = [MetricValue(id=f"metric:{index:03}", name="temperature", value=index, unit="°C") for index in range(44)]
    arguments = {
        "quality": {"score": 0.9969}, "metrics": metrics, "period": {"kind": "monthly"},
        "context": {"temporal_evidence": {"windows": [_window(1)], "provenance_note": "x" * 42_000}},
    }

    packet = analysis_packet(events=events, **arguments)

    retained = {event["id"]: event for event in packet["events"]}
    for outage in outages:
        assert retained[outage.id] == outage.model_dump(mode="json")
    assert packet["events"][0]["id"] == critical.id
    assert [event["id"] for event in packet["events"][1:4]] == [event.id for event in outages]
    assert len(packet["metrics"]) == len(metrics)
    assert packet["provenance"]["truncation"]["omitted"]["events"]["items"] > 0
    assert len(json.dumps(packet, ensure_ascii=False, sort_keys=True).encode("utf-8")) <= ANALYSIS_PACKET_MAX_BYTES
    assert packet == analysis_packet(events=list(reversed(events)), **arguments)


def test_weekly_allocator_keeps_new_context_metrics_and_representative_dhw_event() -> None:
    metrics = [
        MetricValue(id=f"legacy:{index:02d}", name="comfort_metric", value=index, unit="C") for index in range(43)
    ]
    events = [_event(index) for index in range(120)]
    events[0].kind = "dhw_reheat_episode"
    events[0].details = {"full_episode": True, "target_c": 50, "duration_minutes": 12}
    events[1].kind = "reliability_loss"
    context = {
        "house_context": {"room_temperature_median": 21.2, "history": "h" * 8_000},
        "period_comparisons": [{"id": "comparison:weekly", "before": "prior", "after": "current"}],
        "intervention_outcomes": [{"id": "outcome:weekly", "status": "indeterminate"}],
        "reliability": {"losses": [{"id": f"loss:{index}", "kind": "zont_restart"} for index in range(30)]},
        "sensors": {"catalog": [{"id": f"sensor:{index}"} for index in range(30)]},
        "dhw_profiles": {"history": "d" * 10_000},
        "temporal_evidence": {
            "windows": [_window(index) for index in range(100)],
            "exclusion_windows": [{"id": f"exclude:{index}", "started_at": str(index)} for index in range(100)],
        },
    }

    packet = analysis_packet(
        quality={"score": 1.0}, metrics=metrics, events=events, period={"kind": "weekly"}, context=context
    )
    encoded = json.dumps(packet, ensure_ascii=False, sort_keys=True).encode("utf-8")

    assert len(encoded) <= ANALYSIS_PACKET_MAX_BYTES
    assert packet["control_context"]["house_context"]
    assert packet["control_context"]["period_comparisons"]
    assert packet["control_context"]["intervention_outcomes"]
    assert packet["control_context"]["reliability"]
    assert packet["control_context"]["sensors"]
    assert packet["metrics"]
    assert any(
        event["kind"] == "dhw_reheat_episode" and event["details"].get("full_episode")
        for event in packet["events"]
    )
    assert packet == analysis_packet(
        quality={"score": 1.0}, metrics=metrics, events=events, period={"kind": "weekly"}, context=context
    )


@pytest.mark.ydb
def test_reasoning_provider_preserves_budget_privacy_and_records_actual_prompt(tmp_path) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import PROMPT_VERSION, OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    config = AppConfig.model_validate({"openai": {"prompt_version": "legacy-config"}})
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=config, db=db)
    parse = Mock(return_value=SimpleNamespace(
        status="completed", output_text=_StructuredAnalysisResult(summary="Причина пока неизвестна", unknowns=[
            {"id": "u:source", "statement": "Нет подтверждённого погодного источника"}
        ]).model_dump_json(), usage=SimpleNamespace(input_tokens=10, output_tokens=20), id="mock:reasoning",
    ))
    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=parse))
    result = analyst.analyze({"period": {"kind": "daily"}})
    assert result.unknowns[0].id == "u:source" and result.recommendations == []
    kwargs = parse.call_args.kwargs
    assert kwargs["store"] is False and "tools" not in kwargs
    assert kwargs["max_output_tokens"] == 18_000
    assert analyst.ledger.token_usage_this_month() == 30
    call = db.storage.execute("SELECT payload FROM llm_calls LIMIT 1;")[0].rows[0]
    assert __import__("json").loads(call.payload)["prompt_version"] == PROMPT_VERSION
    config.openai.monthly_token_budget = 30
    assert analyst.analyze({"period": {"kind": "daily"}}) == result
    import pytest
    with pytest.raises(RuntimeError, match="budget"):
        analyst.analyze({"period": {"kind": "daily"}, "request_nonce": "new"})
    assert parse.call_count == 1


@pytest.mark.ydb
def test_reasoning_provider_reuses_successful_result_without_second_api_call(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=AppConfig(), db=db)
    parsed = _StructuredAnalysisResult(summary="Повторное чтение")
    parse = Mock(return_value=SimpleNamespace(
        status="completed", output_text=parsed.model_dump_json(),
        usage=SimpleNamespace(input_tokens=11, output_tokens=7), id="mock:idempotent"
    ))
    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=parse))

    first = analyst.analyze({"period": {"kind": "daily"}, "nonce": "same"})
    analyst.dispatch_deadline = 149.9
    monkeypatch.setattr("zont_analyzer.adapters.openai.provider.time.monotonic", lambda: 0.0)
    second = analyst.analyze({"period": {"kind": "daily"}, "nonce": "same"})

    assert first == second
    assert parse.call_count == 1
    assert analyst.ledger.token_usage_this_month() == 18


@pytest.mark.ydb
def test_reasoning_provider_defers_before_reserving_when_deadline_is_too_close(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import AIRequestDeferred, OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=AppConfig(), db=db)
    parse = Mock()
    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=parse))
    analyst.dispatch_deadline = 149.9
    monkeypatch.setattr("zont_analyzer.adapters.openai.provider.time.monotonic", lambda: 0.0)

    packet = {"period": {"kind": "weekly"}}
    with pytest.raises(AIRequestDeferred) as deferred:
        analyst.analyze(packet)

    assert deferred.value.packet == packet
    packet["period"]["kind"] = "changed"
    assert deferred.value.packet == {"period": {"kind": "weekly"}}
    assert "weekly" not in str(deferred.value)

    parse.assert_not_called()
    assert db.storage.execute("SELECT call_key FROM llm_calls;")[0].rows == []


def test_deferred_request_never_carries_an_oversized_packet() -> None:
    from zont_analyzer.adapters.openai.provider import AIRequestDeferred

    assert AIRequestDeferred("later", packet={"data": "x" * ANALYSIS_PACKET_MAX_BYTES}).packet is None


@pytest.mark.ydb
def test_deadline_after_reservation_retains_packet_without_dispatch(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import AIRequestDeferred, OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    analyst = OpenAIAnalyst(api_key="fixture", config=AppConfig(), db=db)
    parse = Mock()
    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=parse))
    clock = [0.0]
    analyst.dispatch_deadline = 150.5
    monkeypatch.setattr("zont_analyzer.adapters.openai.provider.time.monotonic", lambda: clock[0])
    reserve = analyst.ledger.reserve

    def slow_reserve(*args, **kwargs):
        result = reserve(*args, **kwargs)
        clock[0] = 1
        return result

    monkeypatch.setattr(analyst.ledger, "reserve", slow_reserve)
    packet = {"period": {"kind": "weekly"}}
    with pytest.raises(AIRequestDeferred) as deferred:
        analyst.analyze(packet)
    assert deferred.value.packet == packet
    parse.assert_not_called()
    rows = db.storage.execute("SELECT state,sent_at FROM llm_calls;")[0].rows
    assert len(rows) == 1 and rows[0].state == "prepared" and rows[0].sent_at is None


@pytest.mark.ydb
def test_reasoning_provider_accounts_usage_when_structured_output_is_invalid(tmp_path) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=AppConfig(), db=db)
    parse = Mock(return_value=SimpleNamespace(
        status="completed", output_text="", usage=SimpleNamespace(input_tokens=13, output_tokens=29), id="mock:invalid"
    ))
    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=parse))

    import pytest
    with pytest.raises(RuntimeError, match="parsed output"):
        analyst.analyze({"period": {"kind": "daily"}, "nonce": "invalid"})

    assert analyst.ledger.token_usage_this_month() == 42
    with pytest.raises(RuntimeError, match="previously failed"):
        analyst.analyze({"period": {"kind": "daily"}, "nonce": "invalid"})
    assert parse.call_count == 1


@pytest.mark.ydb
def test_ai_ledger_serializes_pending_reservations(tmp_path) -> None:
    from tests.ydb_support import make_database
    from zont_analyzer.adapters.ydb.ai_usage import AiUsageRepository

    db = make_database(tmp_path)
    first, second = AiUsageRepository(db.storage), AiUsageRepository(db.storage)
    assert first.reserve("same", "job", {}, budget=100, estimate=80, billing_month="2026-09") is None
    pending = second.reserve("same", "job", {}, budget=100, estimate=80, billing_month="2026-09")
    assert pending is not None and pending["status"] == "prepared"
    with __import__("pytest").raises(RuntimeError, match="exhausted"):
        second.reserve("other", "job", {}, budget=100, estimate=30, billing_month="2026-09")


@pytest.mark.ydb
def test_request_fingerprint_changes_for_nonce_and_model(tmp_path) -> None:
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=AppConfig(), db=db)
    parse = Mock(side_effect=[
        SimpleNamespace(status="completed", output_text=_StructuredAnalysisResult(summary="one").model_dump_json(),
                        usage=None, id="one"),
        SimpleNamespace(status="completed", output_text=_StructuredAnalysisResult(summary="two").model_dump_json(),
                        usage=None, id="two"),
    ])
    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=parse))

    analyst.analyze({"period": {"kind": "daily"}, "request_nonce": "one"})
    analyst.config.openai.daily_model = "different-model"
    analyst.analyze({"period": {"kind": "daily"}, "request_nonce": "two"})
    assert parse.call_count == 2
    ledger_entries = db.storage.execute("SELECT payload FROM llm_calls;")[0].rows
    assert all(int(json.loads(entry.payload)["charged_tokens"]) > 0 for entry in ledger_entries)


@pytest.mark.ydb
def test_budget_reservation_includes_prompt_and_schema_bytes(tmp_path) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import SYSTEM_PROMPT, OpenAIAnalyst, _StructuredAnalysisResult
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    schema = __import__("json").dumps(_StructuredAnalysisResult.model_json_schema(), ensure_ascii=False, sort_keys=True)
    minimum = len(SYSTEM_PROMPT.encode()) + len(schema.encode()) + 1 + 18_000
    config = AppConfig.model_validate({"openai": {"monthly_token_budget": minimum - 1}})
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=config, db=db)
    parse = Mock(return_value=SimpleNamespace(
        status="completed", output_text=_StructuredAnalysisResult(summary="too late").model_dump_json(), usage=None
    ))
    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=parse))

    import pytest
    with pytest.raises(RuntimeError, match="budget"):
        analyst.analyze({"period": {"kind": "daily"}})
    parse.assert_not_called()


@pytest.mark.ydb
def test_ai_ledger_keeps_old_pending_fingerprint_but_scopes_budget_by_month(tmp_path) -> None:
    from tests.ydb_support import make_database
    from zont_analyzer.adapters.ydb.ai_usage import AiUsageRepository

    db = make_database(tmp_path)
    ledger = AiUsageRepository(db.storage, clock=lambda: 1)
    assert ledger.reserve("stuck", "job", {}, budget=100, estimate=90, billing_month="2025-01") is None
    ledger.mark_sent("stuck")
    later = AiUsageRepository(db.storage)
    assert later.reserve("stuck", "job", {}, budget=1, estimate=1, billing_month="2026-09")["status"] == "sent"
    assert later.reserve("new", "another-job", {}, budget=10, estimate=10,
                         billing_month="2026-09") is None
    assert later.mark_sent("stuck") is False


@pytest.mark.ydb
def test_ai_ledger_fails_closed_on_corruption_and_unknown_usage_stays_charged(tmp_path) -> None:
    import pytest

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.ydb.ai_usage import AiUsageRepository

    db = make_database(tmp_path)
    ledger = AiUsageRepository(db.storage)
    assert ledger.reserve("bad", "job", {}, budget=100, estimate=1, billing_month="2026-08") is None
    db.storage.execute("UPDATE llm_calls SET payload='not-json' WHERE call_key='bad';")
    with pytest.raises(ValueError):
        ledger.reserve("bad", "job", {}, budget=100, estimate=1, billing_month="2026-08")
    assert ledger.reserve("ambiguous", "job", {}, budget=100, estimate=80, billing_month="2026-09") is None
    ledger.mark_sent("ambiguous")
    ledger.mark_unknown("ambiguous", "connection lost")
    with pytest.raises(RuntimeError, match="exhausted"):
        ledger.reserve("another", "another-job", {}, budget=100, estimate=21,
                       billing_month="2026-09")
    assert ledger.mark_sent("ambiguous") is False


@pytest.mark.ydb
def test_prepared_reservation_resumes_after_crash_without_double_dispatch(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock

    import pytest

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=AppConfig(), db=db)
    parse = Mock(return_value=SimpleNamespace(
        status="completed", output_text=_StructuredAnalysisResult(summary="resumed").model_dump_json(),
        usage=None, id="fixture-response",
    ))
    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=parse))
    original = analyst.ledger.mark_sent
    with monkeypatch.context() as patch:
        patch.setattr(analyst.ledger, "mark_sent", Mock(side_effect=RuntimeError("crash before dispatch")))
        with pytest.raises(RuntimeError, match="crash before dispatch"):
            analyst.analyze({"period": {"kind": "daily"}})
    parse.assert_not_called()
    rows = db.storage.execute("SELECT call_key,state FROM llm_calls;")[0].rows
    assert len(rows) == 1 and rows[0].state == "prepared"
    assert analyst.analyze({"period": {"kind": "daily"}}).summary == "resumed"
    assert analyst.analyze({"period": {"kind": "daily"}}).summary == "resumed"
    assert parse.call_count == 1
    assert original(rows[0].call_key) is False
    assert len(db.storage.execute("SELECT call_key FROM llm_calls;")[0].rows) == 1


def test_settings_snapshot_time_comes_from_input_and_preserves_other_intervals() -> None:
    captured = datetime(2026, 9, 13, 4, 24, 50, tzinfo=UTC)
    # Observed model failure: the UTC clock value was relabelled +04:00.
    wrong = '2026-09-13T04:24:50+04:00'
    parsed = _StructuredAnalysisResult(summary='Configured PID with PZA', unknowns=[
        {'id': 'u:settings', 'statement': 'Snapshot does not prove full period history',
         'interval': {'started_at': wrong, 'ended_at': wrong, 'timezone': 'UTC+4'},
         'evidence': [{'id': 'settings:1:pza_curve'}, {'id': 'setting:1:regulation'}]},
        {'id': 'u:mixed', 'statement': 'Mixed observation',
         'interval': {'started_at': wrong, 'ended_at': wrong, 'timezone': 'UTC+4'},
         'evidence': [{'id': 'setting:1:regulation'}, {'id': 'metric:temperature'}]},
        {'id': 'u:other', 'statement': 'Different circuit',
         'interval': {'started_at': wrong, 'ended_at': wrong, 'timezone': 'UTC+4'},
         'evidence': [{'id': 'setting:2:regulation'}]},
    ])
    original = parsed.model_dump_json()
    packet = {'control_context': {'control_settings': {'id': 'settings:1', 'captured_at': captured.isoformat()}}}
    result = _validate_structured_result(parsed, packet)
    assert result.unknowns[0].interval.started_at == captured
    assert result.unknowns[0].interval.ended_at == captured
    assert result.unknowns[0].statement == parsed.unknowns[0].statement
    assert result.unknowns[1].interval == parsed.unknowns[1].interval
    assert result.unknowns[2].interval == parsed.unknowns[2].interval
    assert parsed.model_dump_json() == original
    assert _validate_structured_result(parsed).unknowns == parsed.unknowns


def test_settings_history_packet_preserves_boundaries_and_marks_bounded_omissions() -> None:
    versions = [{"observed_at": index, "last_confirmed_at": None,
                 "boundary": {"after": index - 1, "no_later_than": index, "exact_effective_at": None},
                 "state": {"fields": {"p": {"status": "observed", "value": index}, "padding": "x" * 2000}}}
                for index in range(20)]
    history = {"contract": "control-history-v1", "device_id": "fixture", "circuit_id": "1",
               "incomplete": False, "versions": versions}
    packet = analysis_packet(quality={}, metrics=[], events=[], period={},
                             context={"control_settings_history": history})
    actual = packet["control_context"]["control_settings_history"]
    assert 0 < len(actual["versions"]) < len(versions)
    assert actual["versions"][0]["boundary"]["exact_effective_at"] is None
    assert actual["packet_history_incomplete"] is True
    assert history["versions"] == versions


@pytest.mark.ydb
def test_sdk_invalid_json_is_terminal_and_compact_result_survives_restart(tmp_path) -> None:
    import httpx
    from openai import OpenAI

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    config = AppConfig()
    config.openai.review_reasoning_effort = "high"
    packet = {"period": {"kind": "monthly", "start": "2026-01-01T00:00:00Z"}}
    requests = []

    def fixture(request):
        body = json.loads(request.content)
        requests.append(body)
        output = '{"summary":"unfinished' if len(requests) == 1 else '{"summary":"Recovered"}'
        return httpx.Response(200, json={
            "id": "resp_fixture", "object": "response", "status": "completed", "model": body["model"],
            "output": [{"type": "message", "role": "assistant", "status": "completed", "id": "msg_fixture",
                        "content": [{"type": "output_text", "annotations": [], "text": output}]}],
            "usage": {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
        })

    with httpx.Client(transport=httpx.MockTransport(fixture)) as client:
        for _ in range(2):
            analyst = OpenAIAnalyst(api_key="fixture", config=config, db=db)
            analyst.client = OpenAI(api_key="fixture", http_client=client, max_retries=0)
            assert analyst.analyze(packet).summary == "Recovered"
    assert [body["reasoning"]["effort"] for body in requests] == ["high", "medium"]
    schema = requests[0]["text"]["format"]
    assert schema["strict"] and schema["type"] == "json_schema"
    assert schema["schema"]["additionalProperties"] is False
    assert analyst.ledger.token_usage_this_month() == 40
