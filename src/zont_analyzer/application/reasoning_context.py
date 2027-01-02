"""Bounded historical context; interpretations never become independent facts."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from zont_analyzer.domain import DetectedEvent, Report

REASONING_FIELDS = ("observed_patterns", "hypotheses", "predictions", "unknowns", "recommended_experiment")


def report_facts_fingerprint(report: Report) -> str:
    """Compare report evidence, not bookkeeping or the interpretation itself."""
    return "facts-v2:" + _facts_digest(report, include_ai_provenance=False)


def _matches_ai_baseline(report: Report, baseline: str) -> bool:
    return (report_facts_fingerprint(report) == baseline if baseline.startswith("facts-v2:") else
            _facts_digest(report, include_ai_provenance=True) == baseline)


def reconcile_ai_evidence(report: Report, *, previous: Report | None = None) -> Report:
    """Clear invalidation only when the original AI evidence matches exactly.

    A missing or incompatible historical digest never becomes today's baseline.
    Returning to the original facts can repair an earlier invalidation without
    another model request, including after a temporary compact-cache miss.
    A refresh may migrate root dependency bounds only if restoring the previous
    bounds proves an exact match with the saved original AI baseline.
    """
    baseline = report.context.get("ai_facts_fingerprint")
    if not report.ai_used or not isinstance(baseline, str):
        return report
    fingerprint = report_facts_fingerprint(report)
    matched = _matches_ai_baseline(report, baseline)
    if (not matched and previous is not None and previous.ai_used
            and (previous.context.get("ai_facts_fingerprint") == baseline or (
                previous.context.get("ai_facts_fingerprint") is None and _matches_ai_baseline(previous, baseline)
            ))):
        old = previous.context.get("regulation_facts")
        current = report.context.get("regulation_facts")
        bounds = ("dependency_start", "dependency_end")
        if (isinstance(old, dict) and isinstance(current, dict)
                and any(old.get(key) != current.get(key) or (key in old) != (key in current) for key in bounds)
                and all(isinstance(block[key], str) for block in (old, current) for key in bounds if key in block)):
            proof = report.model_copy(deep=True)
            for key in bounds:
                if key in old:
                    proof.context["regulation_facts"][key] = old[key]
                else:
                    proof.context["regulation_facts"].pop(key, None)
            matched = _matches_ai_baseline(proof, baseline)
    if not matched:
        return report
    context = dict(report.context)
    context["ai_facts_fingerprint"] = fingerprint
    for key in ("regulation_interpretation_stale", "control_settings_interpretation_stale",
                "gas_interpretation_stale"):
        context.pop(key, None)
    if isinstance(context.get("gas"), dict) and context["gas"].get("ai_stale"):
        context["gas"] = {**context["gas"], "ai_stale": False}
    if isinstance(context.get("pilot_ai_reuse"), dict):
        context["pilot_ai_reuse"] = {**context["pilot_ai_reuse"], "facts_changed": False}
    return report.model_copy(update={"context": context}) if context != report.context else report


def _facts_digest(report: Report, *, include_ai_provenance: bool) -> str:
    payload = report.model_dump(mode="json", include={
        "kind", "period_start", "period_end", "timezone", "quality", "metrics", "events", "context",
    })
    context = payload["context"]
    history = context.get("control_settings_history")
    if isinstance(history, dict):
        from zont_analyzer.analytics.settings_history import semantic_history

        context["control_settings_history"] = semantic_history(history)
    from .regulation_refresh import REGULATION_KEYS, semantic_regulation_context

    regulation = semantic_regulation_context(context)
    for key in REGULATION_KEYS:
        if key in regulation:
            context[key] = regulation[key]
    if not include_ai_provenance:
        context.pop("ai_provenance", None)
        for key, field in (("control_settings", "captured_at"),
                           ("heating_analysis", "location_captured_at")):
            value = context.get(key)
            if isinstance(value, dict):
                value.pop(field, None)
    # Archived charts may be rebuilt without changing the monthly facts supplied to the model.
    for key in ("seasonal_overview", "boiler_heating", "calendar_season_comparisons", "input_revision",
                "calculation_version",
                "pilot_ai_reuse", "ai_interpretation_reuse",
                "ai_facts_fingerprint", "gas_interpretation_stale", "timezone_provenance",
                "control_settings_interpretation_stale", "regulation_interpretation_stale"):
        context.pop(key, None)
    gas = context.get("gas")
    if isinstance(gas, dict):
        if report.kind == "seasonal" and isinstance(gas.get("aggregation"), dict):
            gas["aggregation"].pop("selected_total", None)
        if not include_ai_provenance:
            gas.pop("timezone_provenance", None)
        for key in ("ai_stale", "updated", "previous_model_version"):
            gas.pop(key, None)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def reuse_ai_interpretation(previous: Report, current: Report) -> Report:
    """Retain AI with an explicit comparison against its original evidence."""
    context = dict(current.context)
    baseline = previous.context.get("ai_facts_fingerprint")
    prior_reuse = previous.context.get("pilot_ai_reuse") or previous.context.get("ai_interpretation_reuse")
    prior_gas = previous.context.get("gas", {})
    if (not baseline and not prior_reuse and not prior_gas.get("ai_stale")
            and not previous.context.get("regulation_interpretation_stale")
            and not previous.context.get("control_settings_interpretation_stale")):
        baseline = report_facts_fingerprint(previous)
    fingerprint = report_facts_fingerprint(current)
    changed = fingerprint != baseline if baseline else None
    if isinstance(baseline, str) and not baseline.startswith("facts-v2:"):
        # Old digests included metadata added only after a successful AI call.
        # Prove equivalence against that exact digest before upgrading it; never
        # replace an unknown historical baseline with today's changed facts.
        legacy = current.model_copy(deep=True)
        if previous.context.get("ai_provenance") is not None:
            legacy.context["ai_provenance"] = previous.context["ai_provenance"]
        matched = _facts_digest(legacy, include_ai_provenance=True) == baseline
        changed = False if matched else None
        if matched:
            baseline = fingerprint
    if baseline:
        context["ai_facts_fingerprint"] = baseline
    context["pilot_ai_reuse"] = {
        "source_generated_at": original_ai_generated_at(previous),
        "reason": "daily facts recomputed without a duplicate OpenAI call",
        "facts_changed": changed,
    }
    # A deterministic refresh reuses the same successful AI response.  Keep its
    # original model and generation record instead of deriving today's setting.
    if previous.context.get("ai_provenance") is not None:
        context["ai_provenance"] = previous.context["ai_provenance"]
    if isinstance(context.get("gas"), dict):
        context["gas"] = {**context["gas"], "ai_stale": changed is not False}
    if changed is not False:
        context["gas_interpretation_stale"] = True
    else:
        context.pop("gas_interpretation_stale", None)
    from zont_analyzer.analytics.settings_history import semantic_history

    prior_history = previous.context.get("control_settings_history", {})
    current_history = current.context.get("control_settings_history", {})
    if changed is False:
        context.pop("control_settings_interpretation_stale", None)
    elif (semantic_history(prior_history) != semantic_history(current_history)
          or previous.context.get("control_settings_interpretation_stale")):
        context["control_settings_interpretation_stale"] = True
    from .regulation_refresh import regulation_context_fingerprint

    if changed is False:
        context.pop("regulation_interpretation_stale", None)
    elif (regulation_context_fingerprint(previous.context) != regulation_context_fingerprint(current.context)
            or previous.context.get("regulation_interpretation_stale")):
        context["regulation_interpretation_stale"] = True
    return current.model_copy(update={
        "context": context, "summary": previous.summary, "recommendations": previous.recommendations,
        "ai_used": True, **reasoning_payload(previous),
    })


def original_ai_generated_at(report: Report) -> str:
    """Keep the original AI timestamp across repeated deterministic refreshes."""
    for key in ("pilot_ai_reuse", "ai_interpretation_reuse"):
        reuse = report.context.get(key)
        if isinstance(reuse, dict) and isinstance(reuse.get("source_generated_at"), str):
            return str(reuse["source_generated_at"])
    return report.generated_at.isoformat()


def reasoning_payload(value: Any) -> dict[str, Any]:
    return {name: getattr(value, name) for name in REASONING_FIELDS}


def reasoning_context(
    events: list[DetectedEvent], prior: list[Report], timezone: str,
    intervention_history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    def bounded_interventions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep a reproducible fingerprint while bounding verbose raw discovery fields."""
        result: list[dict[str, Any]] = []
        for item in items[:10]:
            value = dict(item)
            experiment = value.get("experiment")
            if not isinstance(experiment, dict):
                result.append(value)
                continue
            copied = dict(experiment)
            snapshot = copied.get("control_snapshot")
            if isinstance(snapshot, dict) and isinstance(snapshot.get("value"), dict):
                snapshot_copy = dict(snapshot)
                raw = snapshot_copy.get("value")
                fields = raw.get("fields") if isinstance(raw, dict) else None
                if isinstance(fields, dict):
                    selected_keys = sorted(fields)[:24]
                    snapshot_copy["value"] = {"fields": {key: fields[key] for key in selected_keys}}
                    snapshot_copy["field_selection"] = {
                        "included": len(selected_keys), "total": len(fields),
                        "reason": "AI context limit; fingerprint identifies the full discovery snapshot",
                    }
                copied["control_snapshot"] = snapshot_copy
            value["experiment"] = copied
            result.append(value)
        return result

    def episodes(items: list[DetectedEvent]) -> list[dict[str, Any]]:
        return [
            {
                "id": event.id, "started_at": event.started_at.isoformat(),
                "ended_at": event.ended_at.isoformat() if event.ended_at else None,
                "timezone": timezone, "facts": {
                    key: value for key, value in event.details.get("facts", {}).items() if key in {
                        "selected_system_mode_name", "dhw_enabled_by_selected_mode", "dhw_temperature_start_c",
                        "dhw_temperature_end_c", "dhw_target_c", "dhw_peak_temperature_c", "duration_minutes",
                        "recovery_minutes", "dhw_status", "episode_observation_continuous", "data_quality_score",
                        "pre_episode_temperature_drop_c_per_hour", "contains_concurrent_or_ambiguous_flags",
                    }
                },
                "inference": {"heating_demand": event.details.get("inference", {}).get("heating_demand", "unknown")},
            }
            for event in items if event.kind == "dhw_reheat_episode"
        ][:2]

    firmware_timeline = [
        {
            "category": experiment["category"],
            "parameter": experiment.get("parameter"),
            "before": experiment.get("before"),
            "after": experiment.get("after"),
            "performed_at": experiment.get("performed_at"),
            **({"changes": experiment["changes"]} if experiment.get("changes") else {}),
            **({"event": experiment["event"], "state": experiment.get("state"),
                "confirmation": experiment.get("confirmation"),
                "telemetry_confirmation": experiment.get("telemetry_confirmation")}
               if experiment.get("event") else {}),
            "source": "owner_recorded_manual_intervention",
            "epistemic_level": "owner_reported" if experiment.get("event") else "owner_confirmed",
        }
        for item in (intervention_history or [])
        if isinstance(item.get("experiment"), dict)
        for experiment in [item["experiment"]]
        if experiment.get("category") in {"firmware_update", "firmware_rollback"}
    ][:10]

    return {
        "dhw_profiles": {
            "current": episodes(events),
            "current_episode_total": sum(event.kind == "dhw_reheat_episode" for event in events),
            "selection": "First two episodes per period; selected evidence is not a complete event census",
            "history": [
                {
                    "report_id": report.id,
                    "period_start": report.period_start.isoformat(),
                    "period_end": report.period_end.isoformat(),
                    "timezone": report.timezone,
                    "quality": report.quality.model_dump(mode="json"),
                    "episodes": episodes(report.events),
                    "episode_total": sum(event.kind == "dhw_reheat_episode" for event in report.events),
                    "equipment_profiles": report.context.get("equipment_profiles", []),
                }
                for report in prior[:3]
            ],
            "firmware": {
                "status": "unknown",
                "reason": "No verified telemetry firmware signal",
                "owner_recorded_timeline": firmware_timeline,
                "timeline_limit": "Owner-reported changes are manual context, not controller telemetry",
            },
            "comparison": "Compare only compatible targets, modes, quality and equipment; water draw is not measured",
        },
        "prior_interpretations": [
            {
                "report_id": report.id, "period_start": report.period_start.isoformat(),
                "period_end": report.period_end.isoformat(), "generated_at": report.generated_at.isoformat(),
                "epistemic_level": "prior_interpretation", "summary": report.summary,
                "observed_patterns": [item.model_dump(mode="json") for item in report.observed_patterns],
                "hypotheses": [item.model_dump(mode="json") for item in report.hypotheses],
                "predictions": [item.model_dump(mode="json") for item in report.predictions],
                "recommended_experiment": (
                    report.recommended_experiment.model_dump(mode="json")
                    if report.recommended_experiment is not None else None
                ),
                "recommendation_titles": [item.title for item in report.recommendations],
            }
            for report in prior[:3] if report.ai_used and not report.context.get("gas_interpretation_stale")
        ],
        "intervention_history": bounded_interventions(intervention_history or []),
        "noise_history": [
            {
                "report_id": report.id, "period_start": report.period_start.isoformat(),
                "period_end": report.period_end.isoformat(), "coverage_pct": report.quality.coverage_pct,
                "selection": "At most two matching events; absence here is not proof of no incidents",
                "events": [event.model_dump(mode="json") for event in report.events
                           if "pulse" in event.kind or "loss" in event.kind or "restart" in event.kind][:2],
            }
            for report in prior[:3]
        ],
    }
