"""Compare heating-season publication on the local YDB benchmark stand."""
from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime, timedelta
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.ydb_lab import Harness, digest
from tools.ydb_lab_observer import ObserveRpc
from tools.ydb_lab_queue import observe_publication_queue
from zont_analyzer.adapters.openai.provider import OpenAIAnalyst
from zont_analyzer.adapters.ydb.application import Database
from zont_analyzer.adapters.ydb.database import YdbConfig
from zont_analyzer.adapters.ydb.publication import PublicationRepository, queue_metrics
from zont_analyzer.application import publication
from zont_analyzer.config import AppConfig, LoadedConfig, Secrets
from zont_analyzer.domain import QualityResult, Report
from zont_analyzer.domain.periods import Period

NOW = datetime(2026, 7, 13, tzinfo=UTC)
WEEK = timedelta(weeks=1)
BATCH_SIZE = 8


def fixture(years):
    def july_monday(year):
        july = datetime(year, 7, 1, tzinfo=UTC)
        return july + timedelta(days=(-july.weekday()) % 7)

    reports = []
    seasons = {}
    quality = QualityResult(score=1, coverage_pct=100, max_gap_seconds=0, stuck_pct=0,
                            implausible_jumps=0, sample_count=100, flags=[])
    for year in range(NOW.year - years, NOW.year):
        left, right = july_monday(year), july_monday(year + 1)
        seasons[(left + 5 * WEEK).date().isoformat()] = (left + 31 * WEEK).date().isoformat()
        for offset in range((right - left) // WEEK):
            start = left + offset * WEEK
            end = start + WEEK
            heating_hours = 50 if 5 <= offset < 31 else 0
            flame_hours = heating_hours * 0.6
            period = Period(kind="weekly", start=start, end=end, observed_end=end, timezone="UTC", complete=True)
            reports.append(Report(
                id=f"synthetic-week-{start.date()}", kind="weekly", period_start=start, period_end=end,
                generated_at=end + timedelta(hours=1), quality=quality, summary="Синтетическая неделя.",
                context={
                    "period": period.model_dump(mode="json"),
                    "boiler_heating": {
                        "known": 168, "heating": heating_hours, "flame": flame_hours, "dhw": 5,
                        "first": 0, "last": 168 if heating_hours else 0,
                    },
                    "gas": {
                        "observed_hours": 168, "flame_hours": flame_hours + 5,
                        "heating_flame_hours": flame_hours, "dhw_flame_hours": 5,
                        "purpose_unknown_flame_hours": 0,
                    },
                },
            ))
    return reports, seasons


def stage_saved_facts(runtime, reports):
    """Create an empty published layout, then save completed canonical weeks."""
    db = runtime.db
    before = publication.publish_reports(runtime, now=NOW)
    assert before["reports"] == before["pending_reports"] == 0
    for report in reports:
        db.save_report(report, report.summary)

    return before["queue_metrics"]


def archive_stamps(archive):
    return {path.relative_to(archive).as_posix(): path.stat().st_mtime_ns
            for path in archive.rglob("*") if path.suffix in {".html", ".json"}}


def check_archive(archive, reports, seasons, expect_heating):
    weekly = {f"weekly/{report.period_start.date()}.html": report for report in reports}
    heating = {f"heating/{start}.html": (start, end) for start, end in seasons.items()} if expect_heating else {}
    manifest = json.loads((archive / "reports.json").read_text())
    hrefs = {entry["href"] for entry in manifest["reports"]}
    expected_hrefs = weekly.keys() | heating.keys()
    assert hrefs == expected_hrefs, f"missing {sorted(expected_hrefs - hrefs)}, extra {sorted(hrefs - expected_hrefs)}"
    assert len(manifest["reports"]) == len(hrefs), "manifest has duplicate hrefs"
    weekly_facts = []
    for href, report in weekly.items():
        html_path = archive / href
        assert html_path.stat().st_size
        payload = json.loads(html_path.with_suffix(".json").read_text())
        assert payload["id"] == report.id
        assert payload["context"]["gas"] == report.context["gas"]
        assert payload["context"]["boiler_heating"] == report.context["boiler_heating"]
        weekly_facts.append((payload["id"], payload["context"]["gas"], payload["context"]["boiler_heating"]))
    for href, (start, end) in heating.items():
        html_path = archive / href
        assert html_path.stat().st_size
        payload = json.loads(html_path.with_suffix(".json").read_text())
        assert payload["kind"] == "heating" and payload["ai_used"] is False
        season = payload["context"]["heating_season"]
        assert (season["start"], season["end"]) == (start, end)
        assert (season["observed_start"], season["observed_end"]) == (start, end)
        assert season["status"] == "ended" and season["duration_days"] == 26 * 7
        weeks = season["weeks"]
        assert [week["state"] for week in weeks] == ["high"] * 26 + ["low"] * 3
        assert all(week["dhw_hours"] == 5 and week["coverage_pct"] == 100 for week in weeks)
        assert [week["heating_hours"] for week in weeks] == [50] * 26 + [0] * 3
        assert [week["flame_hours"] for week in weeks] == [30] * 26 + [0] * 3
        assert all(isclose(week["heating_pct"], 100 * week["heating_hours"] / 168) for week in weeks)
    expected_artifacts = {"reports.json", *hrefs, *(href.removesuffix(".html") + ".json" for href in hrefs)}
    assert set(archive_stamps(archive)) == expected_artifacts
    return {"weekly_reports": len(weekly), "weekly_facts_sha256": digest(weekly_facts),
            "heating_reports": len(heating)}


def check_side_effects(storage, repository, initial_metrics, report_count):
    assert repository.pending_count() == (0, None)
    metrics = queue_metrics(repository.load_meta())
    assert metrics is not None and initial_metrics is not None
    assert metrics["added"] - initial_metrics["added"] == report_count
    assert metrics["requeued"] == initial_metrics["requeued"]
    assert metrics["completed"] - initial_metrics["completed"] == report_count
    assert storage.execute("SELECT COUNT(*) AS count FROM reports;")[0].rows[0].count == report_count
    assert not storage.execute("SELECT job_key FROM jobs WHERE job_key!='publication';")[0].rows
    assert not storage.execute("SELECT call_key FROM llm_calls LIMIT 1;")[0].rows
    assert not storage.execute("SELECT month FROM ai_budget_months LIMIT 1;")[0].rows


def run_case(h, root):
    reports, seasons = fixture(h.years)
    storage = h.capture_storage(YdbConfig(
        "grpc://ydb:2136", "/local", f"heating_{h.args.variant}_{h.years}_{h.repeat}", True,
    ))
    try:
        storage.initialize()
        archive = root / "published"
        config = AppConfig()
        config.home.timezone = "UTC"
        config.pilot.reports_dir = str(archive)
        runtime = h.capture_runtime(LoadedConfig(
            config=config, secrets=Secrets(), config_path=None, data_dir=root, sources={},
        ), Database(storage))
        repo = PublicationRepository(storage)

        def publish():
            return publication.publish_reports(runtime, now=NOW, batch_size=BATCH_SIZE)

        def drain():
            rendered = 0
            max_batches = (len(reports) + BATCH_SIZE - 1) // BATCH_SIZE + 3
            for batch in range(1, max_batches + 1):
                result = publish()
                rendered += result["rendered_reports"]
                if result["pending_reports"] == 0 and not result.get("heating_pending"):
                    return {"rendered_reports": rendered, "pending_reports": 0, "batches": batch}
            raise AssertionError("bounded publication did not drain")

        with patch.object(OpenAIAnalyst, "analyze", side_effect=AssertionError("unexpected AI analysis")) as ai:
            initial_metrics = h.measure(
                "seed_saved_weeks", lambda: stage_saved_facts(runtime, reports), phase="setup",
            )
            drained = h.measure("first_publication", drain)
            assert drained["rendered_reports"] == len(reports)
            evidence = check_archive(archive, reports, seasons, h.args.expect_heating)
            stamps = archive_stamps(archive)
            for retry in range(1, 4):
                result = h.measure(f"idle_publication_{retry}", publish)
                assert result["rendered_reports"] == result["pending_reports"] == 0
                assert not result.get("heating_pending") and not result.get("rendered_heating_reports")
                assert archive_stamps(archive) == stamps
            ai.assert_not_called()
        check_side_effects(storage, repo, initial_metrics, len(reports))
        h.emit({"kind": "heating_validation", **evidence, "ai_calls": 0, "pending_reports": 0,
                "extra_queue_items": 0, "unchanged_idle_artifacts": True})
    finally:
        storage.close()


def summarize(output):
    rows = (json.loads(line) for line in (output / "measurements.jsonl").read_text().splitlines())
    cases = {}
    for row in rows:
        if row["kind"] != "heating_validation" and row.get("phase") != "operation":
            continue
        case = cases.setdefault((row["years"], row["repeat"]), {})
        run = case.setdefault(row["variant"], {"operations": {}})
        if row["kind"] == "heating_validation":
            run["validation"] = {key: row[key] for key in (
                "heating_reports", "weekly_reports", "weekly_facts_sha256", "ai_calls",
                "pending_reports", "extra_queue_items", "unchanged_idle_artifacts",
            )}
        else:
            observation = row["observation"]
            run["operations"][row["scenario"]] = {
                **{key: observation[key] for key in (
                    "measured_ru", "billed_rpc_count", "ru_missing_rpc_count", "measurement_complete",
                    "failed_rpc_count", "stats_complete", "metrics",
                )},
                "elapsed_seconds": row["elapsed_seconds"],
            }
    assert cases
    results = []
    for (years, repeat), variants in sorted(cases.items()):
        baseline, candidate = variants["baseline"], variants["candidate"]
        assert set(baseline["operations"]) == set(candidate["operations"]) == {
            "first_publication", "idle_publication_1", "idle_publication_2", "idle_publication_3",
        }
        assert baseline["validation"]["weekly_facts_sha256"] == candidate["validation"]["weekly_facts_sha256"]
        changes = {}
        for scenario, before in baseline["operations"].items():
            after = candidate["operations"][scenario]
            changes[scenario] = {
                "billed_rpc_count": after["billed_rpc_count"] - before["billed_rpc_count"],
                "measured_ru": after["measured_ru"] - before["measured_ru"]
                if before["measurement_complete"] and after["measurement_complete"] else None,
            }
        results.append({"years": years, "repeat": repeat, **variants, "candidate_minus_baseline": changes})
    (output / "summary.json").write_text(json.dumps(results, sort_keys=True, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summarize", action="store_true")
    parser.add_argument("--variant", choices=["baseline", "candidate"])
    parser.add_argument("--source-sha")
    parser.add_argument("--expect-heating", action="store_true")
    parser.add_argument("--years", nargs="+", type=int, choices=[1, 5, 10], default=[1, 5, 10])
    parser.add_argument("--repeats", type=int, choices=range(1, 11), default=1)
    args = parser.parse_args()
    if args.summarize:
        summarize(args.output)
        return
    if not args.variant or not args.source_sha or len(set(args.years)) != len(args.years):
        parser.error("run requires a variant, source SHA and unique years")
    if any(os.environ.get(name) for name in ("OPENAI_API_KEY", "ZONT_TOKEN", "CLOUD_PUBLICATION_BUCKET")):
        parser.error("lab forbids production credentials and cloud publication")
    expected_source = Path("/artifacts/baseline/src" if args.variant == "baseline" else "/workspace/src")
    assert Path(publication.__file__).is_relative_to(expected_source), "wrong application revision loaded"
    for years in args.years:
        for repeat in range(1, args.repeats + 1):
            h = Harness(args, years, repeat, "heating")
            with (TemporaryDirectory(prefix="ydb-lab-heating-") as root,
                  ObserveRpc(collect_stats=False) as h.observer,
                  observe_publication_queue(h.queue_clock)):
                try:
                    run_case(h, Path(root))
                finally:
                    h.finish()


if __name__ == "__main__":
    main()
