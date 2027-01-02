from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from zont_analyzer.application.ai_provenance import recover_historical_provenance
from zont_analyzer.application.reasoning_context import reuse_ai_interpretation
from zont_analyzer.domain import QualityResult, Report
from zont_analyzer.reports import render_html, render_text


def _report(*, ai_used: bool = True, provenance: dict | None = None) -> Report:
    context = {"ai_provenance": provenance} if provenance is not None else {}
    start = datetime(2026, 9, 7, tzinfo=UTC)
    return Report(
        id="report:daily:1788739200:report-v2", kind="daily", period_start=start,
        period_end=start + timedelta(days=1), generated_at=start + timedelta(days=1),
        summary="Сводка", ai_used=ai_used, context=context,
        quality=QualityResult(score=1, coverage_pct=100, max_gap_seconds=0, stuck_pct=0,
                              implausible_jumps=0, sample_count=1),
    )


def _provenance() -> dict:
    return {
        "requested_model": "gpt-test-requested", "response_model": "gpt-test-response",
        "parameters": {"reasoning_effort": "low", "max_output_tokens": 6000},
        "generated_at": "2026-09-08T00:00:00+00:00", "prompt_version": "analyst-v8.2",
        "schema_version": "analysis-result-v1", "settings_version": "settings-4", "ai_log_id": "llm:1",
    }


def test_provenance_header_is_consistent_for_html_and_text() -> None:
    report = _report(provenance=_provenance())
    text = render_text(report)
    page = render_html(report)
    assert "AI-анализ: gpt-test-response" in text
    assert "AI-анализ: gpt-test-response" in page
    assert "Prompt: analyst-v8.2" in text and "Prompt: analyst-v8.2" in page
    assert "AI-журнал: llm:1" in text and "AI-журнал: llm:1" in page


def test_missing_and_disabled_ai_are_distinct() -> None:
    assert "Модель не сохранена" in render_text(_report())
    assert "Без AI-анализа" in render_text(_report(ai_used=False))


def test_reused_interpretation_keeps_original_provenance() -> None:
    previous = _report(provenance=_provenance())
    current = _report(provenance=None)
    current.generated_at += timedelta(minutes=5)
    reused = reuse_ai_interpretation(previous, current)
    assert reused.context["ai_provenance"] == _provenance()


def test_historical_recovery_requires_one_successful_linked_log() -> None:
    report = _report()
    row = SimpleNamespace(
        id="llm:old", report_id=report.id, status="success", model="gpt-old", reasoning_effort="medium",
        prompt_version="analyst-v7", created_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    restored = recover_historical_provenance(report, [row])
    assert restored.context["ai_provenance"]["requested_model"] == "gpt-old"
    assert restored.context["ai_provenance"]["ai_log_id"] == "llm:old"
    assert "Модель не сохранена" in render_text(recover_historical_provenance(report, [row, row]))


def test_historical_recovery_rejects_wrong_report_and_later_regeneration_log() -> None:
    report = _report()
    wrong = SimpleNamespace(id="llm:wrong", report_id="another", status="success", model="gpt-old",
                            reasoning_effort="medium", prompt_version="v", created_at=report.generated_at)
    later = SimpleNamespace(id="llm:later", report_id=report.id, status="success", model="gpt-new",
                            reasoning_effort="medium", prompt_version="v",
                            created_at=report.generated_at + timedelta(seconds=1))
    assert "ai_provenance" not in recover_historical_provenance(report, [wrong]).context
    assert "ai_provenance" not in recover_historical_provenance(report, [later]).context


@pytest.mark.ydb
def test_provider_persists_response_metadata_and_returns_it_from_cache(tmp_path) -> None:
    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import OpenAIAnalyst, _StructuredAnalysisResult
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=AppConfig(), db=db)
    calls: list[object] = []

    class Parse:
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                status="completed", output_text=_StructuredAnalysisResult(summary="AI summary").model_dump_json(),
                usage=None,
                id="request-1", model="gpt-returned",
            )

    analyst.client = SimpleNamespace(responses=Parse())
    packet = {"period": {"kind": "daily", "start": "2026-09-07T00:00:00+00:00"}}
    first = analyst.analyze(packet)
    second = analyst.analyze(packet)
    assert len(calls) == 1
    assert first.provenance == second.provenance
    assert first.provenance is not None
    assert first.provenance["requested_model"] == analyst.config.openai.daily_model
    assert first.provenance["response_model"] == "gpt-returned"
    assert first.provenance["parameters"]["max_output_tokens"] == 18_000
    assert first.provenance["ai_log_id"].startswith("llm:")


@pytest.mark.ydb
def test_provider_reuses_pre92_ledger_entry_without_a_request(tmp_path) -> None:
    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import PROMPT_VERSION, OpenAIAnalyst
    from zont_analyzer.adapters.ydb.ai import AiResponseCache
    from zont_analyzer.config import AppConfig

    db = make_database(tmp_path)
    config = AppConfig()
    packet = {"period": {"kind": "daily", "start": "2026-09-07T00:00:00+00:00"}}
    encoded = json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    key = hashlib.sha256(json.dumps({"config": {
        "model": config.openai.daily_model, "prompt_version": PROMPT_VERSION,
        "reasoning_effort": config.openai.reasoning_effort, "max_output_tokens": 6000,
    }, "input": encoded}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    AiResponseCache(db.storage).put_success(key, '{"summary":"legacy"}', "{}", "legacy", config.openai.daily_model)
    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=config, db=db)
    def unexpected_request(**_):
        raise AssertionError("the legacy cache must avoid an OpenAI request")

    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=unexpected_request))
    result = analyst.analyze(packet)
    assert result.summary == "legacy"
    assert result.provenance is None


@pytest.mark.ydb
def test_ai_budget_reservations_are_atomic_and_unknown_calls_are_not_reused(tmp_path) -> None:
    from tests.ydb_support import make_database
    from zont_analyzer.adapters.ydb.ai_usage import AiUsageRepository

    db = make_database(tmp_path)
    ledger = AiUsageRepository(db.storage)

    def reserve(key: str) -> bool:
        try:
            ledger.reserve(key, "report:one", {"model": "test"}, budget=15, estimate=10,
                           billing_month="2026-09")
            return True
        except RuntimeError as exc:
            assert "budget" in str(exc)
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(reserve, ("request-a", "request-b"))) == 1
    key = "request-a" if ledger.cached("request-a") else "request-b"
    assert ledger.cached(key) == {"status": "prepared", "error": None}
    assert ledger.mark_sent(key)
    ledger.mark_unknown(key, "transport lost")
    assert ledger.cached(key) == {"status": "unknown", "error": "transport lost"}
    assert ledger.reserve(key, "report:one", {"model": "test"}, budget=15, estimate=10,
                          billing_month="2026-09")["status"] == "unknown"
    assert not ledger.mark_sent(key)


@pytest.mark.ydb
def test_cached_ai_response_survives_budget_exhaustion(tmp_path) -> None:
    from tests.ydb_support import make_database
    from zont_analyzer.adapters.ydb.ai_usage import AiUsageRepository

    db = make_database(tmp_path)
    ledger = AiUsageRepository(db.storage)
    key = "request-success"
    ledger.reserve(key, "report:one", {"model": "test"}, budget=10, estimate=10,
                   billing_month="2026-09")
    assert ledger.mark_sent(key)
    result = {"summary": "cached", "provenance": {"requested_model": "test"}}
    ledger.finish_success(key, result, result["provenance"], settings_version="v1", model="test",
                          input_tokens=0, cached_tokens=0, output_tokens=0, charge_reserved=True)
    assert ledger.cached(key)["result"] == result
    assert ledger.reserve(key, "report:one", {"model": "test"}, budget=0, estimate=10,
                          billing_month="2026-09")["result"] == result


@pytest.mark.ydb
def test_provider_never_retries_a_request_with_unknown_outcome(tmp_path) -> None:
    import pytest

    from tests.ydb_support import make_database
    from zont_analyzer.adapters.openai.provider import OpenAIAnalyst
    from zont_analyzer.config import AppConfig

    analyst = OpenAIAnalyst(api_key="not-a-real-key", config=AppConfig(), db=make_database(tmp_path))
    calls = 0

    def fail(**kwargs):
        nonlocal calls
        calls += 1
        raise ConnectionError("connection lost after send")

    analyst.client = SimpleNamespace(responses=SimpleNamespace(create=fail))
    packet = {"period": {"kind": "daily", "start": "2026-09-07T00:00:00+00:00"}}
    with pytest.raises(RuntimeError, match="unknown"):
        analyst.analyze(packet)
    with pytest.raises(RuntimeError, match="unknown"):
        analyst.analyze(packet)
    assert calls == 1
