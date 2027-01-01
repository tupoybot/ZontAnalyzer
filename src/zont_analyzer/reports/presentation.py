"""Presentation of existing report facts; no analysis or persistence."""

from __future__ import annotations

import html
import json
import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any, TypeGuard
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from zont_analyzer.application.gas_cost import format_cost
from zont_analyzer.domain import Report

from .gas_validation import VALIDATION_NOTE, validation_lines, validation_summary
from .timezone_labels import timezone_label
from .wording import normalize_report_for_display


def esc(value: Any) -> str:
    return html.escape(str(value))


def target_band_note(report: Report, current_comfort_band_c: float | None = None) -> str:
    """Explain the analytical tolerance once, retaining historical thresholds."""
    metrics = [metric for metric in report.metrics if metric.name in {
        "time_in_target_band_pct", "time_above_target_band_pct", "time_below_target_band_pct",
    }]
    if not metrics:
        return ""
    stored = [metric.context.get("comfort_band_c") for metric in metrics]
    known = [value for value in stored if isinstance(value, (int, float))
             and not isinstance(value, bool) and math.isfinite(value) and value > 0]
    if known and any(value != known[0] for value in known):
        return ""
    band = known[0] if known else current_comfort_band_c
    if not isinstance(band, (int, float)) or isinstance(band, bool) or not math.isfinite(band) or band <= 0:
        return ""
    prefix = "Допуск анализа" if known else "Текущий допуск анализа"
    value = f"{band:g}".replace(".", ",")
    return (
        f"{prefix} относительно уставки: ±{value} °C. "
        "«В диапазоне» включает отклонения в пределах этого допуска; "
        "«ниже» и «выше диапазона» — только выход за его границы."
    )


def regulation_interpretation_stale(report: Report) -> bool:
    return report.ai_used and any(report.context.get(key) for key in (
        "regulation_interpretation_stale", "control_settings_interpretation_stale",
    ))


def ai_freshness_notice(report: Report) -> str:
    """Explain recorded fact changes without discarding the saved analysis."""
    if regulation_interpretation_stale(report):
        gas = report.context.get("gas")
        gas_note = (" Расход газа также пересчитан." if report.context.get("gas_interpretation_stale")
                    or isinstance(gas, dict) and gas.get("ai_stale") else "")
        provenance = report.context.get("ai_provenance")
        source = provenance.get("generated_at") if isinstance(provenance, dict) else None
        if not source:
            for key in ("pilot_ai_reuse", "ai_interpretation_reuse"):
                reuse = report.context.get(key)
                if isinstance(reuse, dict) and reuse.get("source_generated_at"):
                    source = reuse["source_generated_at"]
                    break
        stamp = ""
        if isinstance(source, str):
            try:
                moment = datetime.fromisoformat(source)
                if moment.tzinfo is not None:
                    stamp = " от " + moment.astimezone(ZoneInfo(report.timezone)).strftime("%d.%m.%Y %H:%M")
            except (ValueError, ZoneInfoNotFoundError):
                pass
        facts = report.context.get("regulation_facts")
        if not isinstance(facts, dict) or not facts.get("circuits") or facts.get("incomplete"):
            return ("Расчётные наблюдения отопления требуют обновления. "
                    f"Сохранённый анализ ИИ{stamp} относится к данным исходного ответа; "
                    "новый запрос ИИ не выполнялся." + gas_note)
        changed = ("История настроек отопления обновлена" if report.context.get("control_settings_interpretation_stale")
                   else "Расчётные наблюдения отопления обновлены")
        return (changed + f" после ответа ИИ. Сохранённый анализ ИИ{stamp} "
                "может не учитывать эти изменения; новый запрос ИИ не выполнялся." + gas_note)
    gas = report.context.get("gas")
    pilot_reuse = report.context.get("pilot_ai_reuse")
    baseline = report.context.get("ai_facts_fingerprint")
    if (isinstance(pilot_reuse, dict) and pilot_reuse.get("facts_changed") is True
            and isinstance(baseline, str) and not baseline.startswith("facts-v2:")):
        # The legacy comparator included AI/discovery bookkeeping, so its
        # mismatch does not prove that the evidence changed.
        pilot_reuse = {**pilot_reuse, "facts_changed": None}
    if isinstance(pilot_reuse, dict) and pilot_reuse.get("facts_changed") is False:
        pilot_reuse = None
    failed_reuse = report.context.get("ai_interpretation_reuse")
    reuse = pilot_reuse or failed_reuse
    if not (reuse or isinstance(gas, dict) and gas.get("ai_stale")):
        if report.ai_used and isinstance(gas, dict) and "reliability_index_pct" in gas:
            return (
                "Показатель качества газовой модели обновлён: теперь показана ошибка проверки по счётчику. "
                "Сохранённый текст AI может ссылаться на прежний условный индекс надёжности."
            )
        return ""
    source = reuse.get("source_generated_at") if isinstance(reuse, dict) else None
    stamp = ""
    if isinstance(source, str):
        try:
            moment = datetime.fromisoformat(source)
            if moment.tzinfo is not None:
                stamp = " от " + moment.astimezone(ZoneInfo(report.timezone)).strftime("%d.%m.%Y %H:%M")
        except (ValueError, ZoneInfoNotFoundError):
            pass
    if pilot_reuse:
        if not isinstance(pilot_reuse, dict) or pilot_reuse.get("facts_changed") is not True:
            return (
                f"Пояснение AI{stamp} сохранено после автоматического пересчёта. "
                "Точное сравнение с исходными данными AI недоступно."
            )
        return (
            "Показатели автоматически пересчитаны после обновления данных. "
            f"Пояснение AI{stamp} сохранено без повторного запроса и может не учитывать эти изменения."
        )
    if failed_reuse:
        return (
            "Обновить пояснение AI не удалось. "
            f"Сохранён предыдущий ответ{stamp}; он может не учитывать текущие показатели."
        )
    return (
        "Расчёт расхода газа обновлён после AI-ответа. "
        "Пояснение AI может не учитывать текущие значения расхода."
    )


def number(value: Any, unit: str = "") -> str:
    if not isinstance(value, (int, float)):
        return "Нет данных"
    return f"{value:,.1f}".replace(",", " ").replace(".", ",") + (f" {unit}" if unit else "")


def debug(value: Any, label: str = "Технические данные") -> str:
    return (
        '<details class="debug-only"><summary>'
        + esc(label)
        + "</summary><pre>"
        + esc(json.dumps(value, ensure_ascii=False, indent=2, default=str))
        + "</pre></details>"
    )


def hero(report: Report) -> str:
    report = normalize_report_for_display(report)
    insufficient = report.quality.score < 0.6 or not report.quality.sample_count
    alerts = [e for e in report.events if e.severity in {"warning", "critical"}]
    stale = regulation_interpretation_stale(report)
    urgent = [r for r in report.recommendations if r.priority in {"high", "critical"}] if not stale else []
    if urgent:
        title, state = urgent[0].title, "warning"
    elif insufficient:
        title, state = "Недостаточно данных для оценки", "warning"
    elif any(e.severity == "critical" for e in alerts):
        title, state = "Есть события, требующие внимания", "warning"
    elif not report.metrics:
        title, state = "Недостаточно данных для оценки", "warning"
    else:
        title, state = "Работа системы за период", "info"
        # Only use an affirmative healthy headline when the report itself says so.
        normal = (
            "штатно",
            "в норме",
            "не требуют вмешательства",
            "неисправности нет",
            "неисправность не обнаружена",
            "критических проблем нет",
            "аномалий не выявлено",
        )
        if not stale and any(phrase in report.summary.lower() for phrase in normal):
            title, state = "Система работает штатно", "success"
    summary = report.summary
    notice = ai_freshness_notice(report)
    correction = (
        '<p class="chart-note">Расчёты уставок обновлены. Текст AI сохранён из предыдущей версии отчёта.</p>'
        if report.ai_used and report.context.get("setpoint_recalculation") and not notice else ""
    )
    freshness = f'<p class="gas-period-stale" role="status">{esc(notice)}</p>' if notice else ""
    summary_html = f'<p class="lead">{esc(summary)}</p>'
    return (
        f'<section class="hero {state}"><span class="eyebrow">СОСТОЯНИЕ СИСТЕМЫ</span>'
        f'<h1>{esc(title)}</h1>{freshness}{summary_html}{correction}</section>'
    )


def period_target(report: Report) -> tuple[float | None, float | None]:
    """Use historical means for period cards, retaining old canonical evidence."""
    if report.kind not in {"weekly", "monthly", "seasonal"}:
        value = report.context.get("current_target_c")
        return (float(value), None) if isinstance(value, (int, float)) else (None, None)
    value = report.context.get("period_target_mean_c")
    coverage = report.context.get("period_target_coverage_pct")
    if value is None:
        temporal = report.context.get("temporal_evidence", {})
        quality = temporal.get("quality", {}) if isinstance(temporal, dict) else {}
        signal = quality.get("target_temperature", {}) if isinstance(quality, dict) else {}
        value = signal.get("mean") if isinstance(signal, dict) else None
        coverage = signal.get("coverage_pct") if isinstance(signal, dict) else None
    if (
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        and isinstance(coverage, (int, float)) and math.isfinite(coverage) and 0 < coverage <= 100
    ):
        return float(value), float(coverage)
    return None, 0.0


def _gas_value(value: Any, unit: str = "") -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return "Нет данных"
    if unit.startswith("м³"):
        return f"{value:.2f}".replace(".", ",") + f" {unit}"
    return number(value, unit)


def _cost_value(cost: Any) -> str | None:
    """Format a present cost contract, while preserving old reports without one."""
    if not isinstance(cost, Mapping):
        return None
    return format_cost(cost)


def _volume_and_cost(value: Any, cost: Any, unit: str = "м³") -> str:
    volume = _gas_value(value, unit)
    money = _cost_value(cost)
    return f"{volume} · {money}" if money and money != "Стоимость неизвестна" else volume


def gas_cost_lines(cost: Any) -> list[str]:
    """Explain incomplete and multi-month pricing without inventing missing money."""
    if not isinstance(cost, Mapping):
        return []
    lines: list[str] = []
    status = str(cost.get("status") or "unknown")
    if status == "partial":
        priced = cost.get("priced_volume_m3")
        unpriced = cost.get("unpriced_volume_m3")
        raw_limitations = cost.get("limitations")
        limitations = {str(value) for value in raw_limitations} if isinstance(raw_limitations, list) else set()
        parts = ["Стоимость рассчитана частично"]
        if isinstance(priced, (int, float)) and not isinstance(priced, bool):
            parts.append(f"с тарифом {_gas_value(priced, 'м³')}")
        if isinstance(unpriced, (int, float)) and not isinstance(unpriced, bool):
            parts.append(f"без тарифа {_gas_value(unpriced, 'м³')}")
        lines.append("; ".join(parts) + ".")
        if limitations & {"gas_volume_unavailable_for_tariff_month", "volume_distribution_unavailable"}:
            lines.append("Для части периода расход по календарным месяцам неизвестен.")
        elif limitations & {"tariff_unavailable", "tariff_unavailable_for_part_of_period"}:
            lines.append("Для части расхода тариф не задан.")
    elif status == "unknown":
        raw_limitations = cost.get("limitations")
        limitations = {str(value) for value in raw_limitations} if isinstance(raw_limitations, list) else set()
        if limitations & {"tariff_unavailable", "tariff_unavailable_for_part_of_period"}:
            reason = "для расхода нет действующего тарифа"
        elif limitations & {
            "volume_distribution_unavailable", "gas_volume_unavailable_for_tariff_month",
            "evaluated_period_tariff_weights_unavailable",
        }:
            reason = "недостаточно данных для распределения расхода по календарным месяцам"
        elif "gas_volume_unavailable" in limitations:
            reason = "недостаточно данных о расходе"
        elif "currencies_not_comparable" in limitations:
            reason = "валюты сравниваемых периодов различаются"
        else:
            reason = "недостаточно данных для расчёта"
        lines.append(f"Стоимость неизвестна: {reason}.")

    slices = cost.get("slices")
    if isinstance(slices, list) and len(slices) > 1:
        lines.append("Стоимость по календарным месяцам:")
        for item in slices:
            if not isinstance(item, dict):
                continue
            slice_cost = {
                "status": "available",
                "amounts": [{"currency": item.get("currency"), "amount": item.get("amount")}],
            }
            try:
                start = datetime.fromisoformat(str(item.get("start"))).astimezone(
                    ZoneInfo(str(cost.get("timezone") or "UTC"))
                ).strftime("%Y-%m")
            except (TypeError, ValueError, ZoneInfoNotFoundError):
                start = "месяц не указан"
            price = item.get("price_per_m3")
            currency = item.get("currency")
            rate = (
                format_cost({"status": "available", "amounts": [{"currency": currency, "amount": price}]})
                if price is not None and currency else None
            )
            suffix = f"; тариф {rate}/м³" if rate else "; тариф не указан"
            lines.append(f"{start}: {_volume_and_cost(item.get('volume_m3'), slice_cost)}{suffix}")
    elif cost.get("basis") == "calendar_month_tariffs" and status in {"available", "partial"}:
        lines.append("Стоимость рассчитана по тарифу календарного месяца.")
    return lines


def compact_percent(value: float) -> str:
    return f"{value:.1f}".replace(".", ",").rstrip("0").rstrip(",") + "%"


_GAS_REASONS = {
    "invalid_exposure": "Некорректный интервал телеметрии",
    "no_calibrated_rate": "Недостаточно данных для калибровки расхода",
    "insufficient_observed_flame": "Наблюдений горения недостаточно для оценки пропусков",
    "incomplete_passport_range": "Паспортный диапазон расхода указан не полностью",
    "invalid_meter_interval": "Некорректный интервал показаний исключён",
    "invalid_feature_shape": "Неполные признаки режима исключены",
    "telemetry_gaps_excluded": "Интервалы с большими пропусками исключены из калибровки",
    "positive_meter_volume_without_flame": "Расход счётчика не объясняется наблюдаемым горением",
    "shared_meter_gas_stove_unseparated": "Расход плиты не отделён от общего счётчика",
    "meter_scope_unconfirmed": "Другие потребители общего счётчика не подтверждены",
    "passport_prior_without_meter_readings": "Предварительная оценка по паспорту без калибровки счётчиком",
    "no_valid_meter_intervals": "Нет пригодных интервалов для калибровки",
    "mean_model_selected": "Использован средний расход во время горения",
    "insufficient_interval_diversity": "Разнообразия режимов недостаточно для таблицы модуляции",
    "unobserved_modulation_bins_use_mean_or_prior": "Ненаблюдавшиеся режимы используют среднее или паспорт",
    "low_support_modulation_bins": "Мало наблюдений в части диапазонов модуляции",
    "no_heldout_validation": "Нет независимой отложенной проверки точности",
    "extrapolated_unknown_modulation": "Модуляция части наблюдаемого горения неизвестна",
    "extrapolated_modulation_range": "Есть режимы вне поддержанной калибровки",
    "telemetry_gap_estimated_from_observed_mix": "Короткие пропуски оценены по наблюдаемым режимам",
    "calibration_is_stale": "Калибровка устарела",
    "observed_burner_off": "На наблюдаемом интервале горения не было",
    "insufficient_telemetry_coverage": "Покрытия телеметрии недостаточно для итога периода",
}


def gas_purpose_text(report: Report) -> list[str]:
    """Keep modelled purpose volumes separate from whole-meter readings."""
    gas = report.context.get("gas")
    if not isinstance(gas, dict):
        return []
    split = gas.get("purpose_split")
    if not isinstance(split, dict):
        return []

    def valid(value: Any) -> TypeGuard[float]:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0

    def volume(value: Any, cost: Any = None) -> str:
        return _volume_and_cost(value, cost) if valid(value) else "Нет данных"

    total = split.get("total_modelled_m3")
    gap = split.get("unallocated_m3")
    partial_aggregate = split.get("status") == "partial" and isinstance(gas.get("aggregation"), dict)
    if partial_aggregate and valid(total):
        allocated = split.get("allocated_observed_m3")
        if not (valid(allocated) and valid(gap) and math.isclose(allocated + gap, total, rel_tol=1e-6)):
            total = None
    lines = ["Распределение газа по назначению — оценка по работе горелки."]
    if gas.get("status") == "measured":
        lines.append("Показание общего счётчика и оценка распределения рассчитаны отдельно; их итоги могут отличаться.")
    if gas.get("scope") == "shared_meter" or split.get("scope") == "shared_meter_model":
        lines.append("Модель опирается на общий счётчик; другие газовые потребители не отделены.")
    if split.get("status") == "unknown":
        lines.append("Для распределения недостаточно данных.")
        return lines
    total_label = (
        "Расход по модели за дни с распределением"
        if partial_aggregate
        else "Расход по модели за период"
    )
    lines.append(f"{total_label}: " + volume(total, split.get("cost")))
    if not valid(total):
        lines.append("Известна только наблюдаемая часть; доли от всего периода не определены.")
    components = split.get("components")
    if not isinstance(components, dict):
        return lines
    for key, label in (("heating", "Отопление"), ("dhw", "ГВС"),
                       ("purpose_unknown", "Назначение не определено")):
        item = components.get(key)
        value = item.get("volume_m3") if isinstance(item, dict) else None
        share = (f" · {value / total * 100:.1f}%".replace(".", ",")
                 if valid(value) and valid(total) and total > 0 else "")
        cost = item.get("cost") if isinstance(item, dict) else None
        lines.append(f"{label}: {volume(value, cost)}{share}")
    if valid(gap) and gap > 0:
        lines.append("Не распределено из-за пропусков телеметрии: " + volume(gap, split.get("unallocated_cost")))
    if valid(total) and total > 0:
        lines.append("Проценты рассчитаны от расхода по модели, с учётом нераспределённой части.")
    return lines


_GAS_SCOPES = {
    "boiler": "котёл", "shared_meter": "оценка по общему счётчику",
    "whole_meter": "весь счётчик", "unknown": "охват неизвестен", "mixed": "разный охват по дням",
}


def _gas_from_months(gas: Mapping[str, Any]) -> bool:
    return gas.get("algorithm_version") == "gas-season-monthly-v1"


def gas_scope_totals(gas: dict[str, Any]) -> list[str]:
    """Describe mixed-scope subtotals without inventing a combined total."""
    aggregation = gas.get("aggregation")
    if _gas_from_months(gas) or gas.get("scope") != "mixed" or not isinstance(aggregation, dict):
        return []
    rows = aggregation.get("scope_totals")
    if not isinstance(rows, list):
        rows = []
    lines = ["Разные источники по дням; общий объём и его стоимость не складываются."]
    for row in rows:
        if not isinstance(row, dict):
            continue
        scope = _GAS_SCOPES.get(str(row.get("scope")), "охват неизвестен")
        days = row.get("days")
        day_count = (
            f"{days:g}" if isinstance(days, (int, float)) and not isinstance(days, bool)
            and math.isfinite(days) and days >= 0 else "неизвестно"
        )
        volume = row.get("volume_m3")
        amount = (
            _volume_and_cost(volume, row.get("cost"))
            if isinstance(volume, (int, float)) and not isinstance(volume, bool)
            and math.isfinite(volume) and volume >= 0 else "Нет данных"
        )
        lines.append(f"{scope.capitalize()} · дней: {day_count} · {amount}")
    return lines


def selected_gas_total_lines(total: dict[str, Any], *, from_months: bool = False) -> list[str]:
    """Describe the evidence quality of a sum of saved gas values."""
    volume = total.get("volume_m3")
    included = total.get("included_days")
    expected = total.get("expected_days")
    def valid_days(value: Any) -> TypeGuard[float]:
        return (
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0
        )
    if not valid_days(volume):
        return []
    day_label = (
        f"{included:g}/{expected:g} дней"
        if valid_days(included) and valid_days(expected) else "число дней неизвестно"
    )
    lines = [] if from_months else [f"Сумма дневных значений: {_gas_value(volume, 'м³')}."]
    lines.append(f"Учтено {day_label}.")
    accuracy = total.get("accuracy")
    if isinstance(accuracy, dict):
        counts = []
        for key, label in (
            ("measured_days", "измерено"), ("estimated_days", "оценено"),
            ("extrapolated_days", "экстраполировано"), ("partial_days", "частично"),
        ):
            value = accuracy.get(key)
            if valid_days(value) and value:
                counts.append(f"{label}: {value:g}")
        coverage = accuracy.get("telemetry_coverage_pct")
        if valid_days(coverage):
            counts.append(f"покрытие телеметрии: {_gas_value(coverage, '%')}")
        if counts:
            lines.append("Качество данных — " + "; ".join(counts) + ".")
        validations = accuracy.get("model_validation")
        if isinstance(validations, list):
            for validation in validations:
                if not isinstance(validation, dict):
                    continue
                days = validation.get("estimated_days")
                intervals = validation.get("heldout_interval_count")
                error = validation.get("relative_error_pct")
                if (
                    valid_days(days) and days > 0 and valid_days(intervals) and intervals > 0
                    and isinstance(error, (int, float)) and not isinstance(error, bool)
                    and math.isfinite(error) and error >= 0
                ):
                    lines.append(
                        "Ошибка модели на "
                        f"{intervals:g} проверочных интервалах — {_gas_value(error, '%')} "
                        f"(использована за {days:g} дн.)."
                    )
        lower, upper = accuracy.get("lower_m3"), accuracy.get("upper_m3")
        if (
            valid_days(lower) and valid_days(upper)
            and lower <= volume <= upper
        ):
            span = f"{_gas_value(lower, 'м³')} — {_gas_value(upper, 'м³')}"
            if from_months:
                lines.append(f"Сумма сохранённых расчётных границ по месяцам и краям сезона — {span}.")
            else:
                lines.append(f"Сумма границ дневных оценок: {span}; это не вероятностный интервал.")
    scopes = total.get("scope_totals")
    if isinstance(scopes, list) and scopes:
        parts = []
        for row in scopes:
            if not isinstance(row, dict):
                continue
            label = _GAS_SCOPES.get(str(row.get("scope")), "охват неизвестен")
            days = row.get("days")
            if valid_days(days):
                parts.append(f"{label}: {days:g} дн.")
        if parts:
            note = "Состав: " + "; ".join(parts)
            if isinstance(accuracy, dict) and accuracy.get("mixed_scopes"):
                note += " (охват источников различается; возможен бытовой газ)."
            else:
                note += "."
            lines.append(note)
    return lines


def selected_season_gas_total(report: Report) -> dict[str, Any] | None:
    if report.kind != "seasonal":
        return None
    gas = report.context.get("gas")
    if isinstance(gas, dict):
        if _gas_from_months(gas):
            return None
        aggregation = gas.get("aggregation")
        selected = aggregation.get("selected_total") if isinstance(aggregation, dict) else None
        if isinstance(selected, dict):
            return {str(key): value for key, value in selected.items()}
    overview = report.context.get("seasonal_overview")
    selected = overview.get("gas_selected_total") if isinstance(overview, dict) else None
    if isinstance(selected, dict):
        return {str(key): value for key, value in selected.items()}
    return None


def gas_period_card(report: Report) -> str:
    """Render the local gas estimate contract without inventing unavailable values."""
    gas = report.context.get("gas")
    if not isinstance(gas, dict):
        gas = {}
    status = str(gas.get("status") or "unknown")
    from_months = _gas_from_months(gas)
    selected_total = selected_season_gas_total(report)
    selected_volume = selected_total.get("volume_m3") if selected_total else None
    selected_valid = (
        isinstance(selected_volume, (int, float)) and not isinstance(selected_volume, bool)
        and math.isfinite(selected_volume) and selected_volume >= 0
    )
    status_labels = {
        "unknown": "нет данных", "measured": "измерено", "estimated": "оценено",
        "extrapolated": "экстраполировано", "partial": "сумма известных дней",
    }
    mixed_scope = gas.get("scope") == "mixed" and not from_months
    status_label = (
        "сумма выбранных дневных значений" if selected_valid else
        "разные источники по дням" if mixed_scope else status_labels.get(status, "нет данных")
    )
    volume = _gas_value(selected_volume, "м³") if selected_valid else "Разные источники" if mixed_scope else (
        _volume_and_cost(gas.get("volume_m3"), gas.get("cost"))
        if status != "unknown" else "Нет данных"
    )
    bounds = []
    lower, upper = gas.get("lower_m3"), gas.get("upper_m3")
    if not selected_valid and isinstance(lower, (int, float)) and not isinstance(lower, bool):
        bounds.append(f"от {_gas_value(lower, 'м³')}")
    if not selected_valid and isinstance(upper, (int, float)) and not isinstance(upper, bool):
        bounds.append(f"до {_gas_value(upper, 'м³')}")
    volume_label = (
        "Сумма дневных значений" if selected_valid else
        "Расход по отдельным источникам" if mixed_scope else
        "Расход за дни с оценкой" if status == "partial" else "Расход газа за период"
    )
    details: list[str] = [f"{volume_label}: {volume}", f"Статус: {status_label}"]
    monthly_evidence: list[str] = []
    if from_months:
        details.append("Суммы расхода, стоимости и распределения взяты из сохранённых данных по месяцам.")
        overview = report.context.get("seasonal_overview")
        if isinstance(overview, dict) and overview.get("algorithm_version") == "seasonal-overview-v2":
            summary = overview.get("gas_selected_total")
            if isinstance(summary, dict):
                monthly_evidence = selected_gas_total_lines(summary, from_months=True)
                details.extend(monthly_evidence)
    if bounds and not monthly_evidence:
        details.append("Диапазон: " + " — ".join(bounds))
    if status == "unknown" and isinstance(gas.get("observed_volume_m3"), (int, float)):
        details.append("Оценка только наблюдаемой части: " + _gas_value(gas["observed_volume_m3"], "м³"))
    details.extend(validation_lines(gas))
    if selected_total and selected_valid:
        details.extend(selected_gas_total_lines(selected_total)[1:])
    else:
        details.extend(gas_scope_totals(gas))
    coverage = gas.get("coverage_pct")
    if not monthly_evidence and isinstance(coverage, (int, float)) and not isinstance(coverage, bool):
        details.append(f"Покрытие: {_gas_value(coverage, '%')}")
    observed_days = gas.get("observed_days")
    if not monthly_evidence and isinstance(observed_days, (int, float)) and not isinstance(observed_days, bool):
        details.append(f"Знаменатель: {observed_days:g} календарных суток обработанной части периода")
    for key, cost_key, label, unit in (
        ("average_daily_m3", "average_daily_cost", "Среднее за сутки", "м³/сутки"),
        (
            "average_weekly_m3", "average_weekly_cost",
            "Среднее за 7 суток (не итог конкретной недели)", "м³/неделю",
        ),
    ):
        if isinstance(gas.get(key), (int, float)) and not isinstance(gas.get(key), bool):
            details.append(f"{label}: {_volume_and_cost(gas[key], gas.get(cost_key), unit)}")
    if gas.get("complete") is False:
        details.append("Период неполный.")
    for key in ("source", "uncertainty_method"):
        if from_months and (key == "source" or monthly_evidence):
            continue
        if gas.get(key):
            details.append(str(gas[key]))
    version = gas.get("model_version")
    if version:
        details.append(f"Модель: {version}")
    reasons = gas.get("reasons")
    if isinstance(reasons, list) and reasons:
        details.append("Ограничения: " + "; ".join(_GAS_REASONS.get(str(item), str(item)) for item in reasons))
    scope = gas.get("scope")
    if scope:
        details.append("Охват: " + _GAS_SCOPES.get(str(scope), str(scope)))
    intervals = gas.get("measured_intervals")
    interval_rows = []
    if isinstance(intervals, list):
        for item in intervals:
            if not isinstance(item, dict):
                continue
            start = str(item.get("start", item.get("before_start", "неизвестно")))[:10]
            end = str(item.get("end", item.get("after_end", "неизвестно")))[:10]
            volume_text = _volume_and_cost(item.get("volume_m3"), item.get("cost"))
            residual = item.get("predicted_residual_m3", item.get("residual_m3"))
            residual_text = (
                f"; невязка модели {_gas_value(residual, 'м³')}"
                if isinstance(residual, (int, float)) else ""
            )
            interval_rows.append(f"<li>{esc(start)} — {esc(end)}: {esc(volume_text)}{esc(residual_text)}</li>")
    interval_details = (
        '<details class="gas-measured-intervals"><summary>Измеренные интервалы</summary>'
        "<p>Объём измерен за весь интервал между показаниями; даты имеют точность до дня.</p><ul>"
        + "".join(interval_rows) + "</ul></details>"
        if interval_rows else ""
    )
    purpose_lines = gas_purpose_text(report)
    purpose_details = (
        '<ul class="gas-purpose-split">' + "".join(f"<li>{esc(line)}</li>" for line in purpose_lines) + "</ul>"
        if purpose_lines else ""
    )
    return (
        '<details class="metric-group gas-period-card"><summary id="gas-period-title">Газ</summary>'
        f'<p class="gas-period-details">{esc(" · ".join(details))}</p>'
        + purpose_details
        + "".join(f'<p class="gas-cost-note">{esc(line)}</p>'
                 for line in gas_cost_lines(None if mixed_scope or selected_valid else gas.get("cost")))
        + interval_details
        + debug(gas, "Расход газа / происхождение")
        + "</details>"
    )


def gas_savings_text(report: Report) -> list[str]:
    savings = report.context.get("gas_savings")
    if not isinstance(savings, dict):
        return []
    if savings.get("status") != "available":
        return ["Экономия газа: " + str(savings.get("reason") or "Недостаточно данных.")]
    lines = ["Экономия газа"]
    labels = {"effect_indistinguishable": "эффект неразличим на фоне неопределённости",
              "estimated": "оценка", "confounded": "эффект смешан с другими изменениями",
              "extrapolated": "экстраполяция", "model_only": "модельная оценка",
              "measured": "проверено последующими показаниями"}
    for item in savings.get("comparisons", []):
        if not isinstance(item, dict):
            continue
        before = str(item.get("before_start", "неизвестно"))[:10]
        after = str(item.get("after_start", "неизвестно"))[:10]
        raw, normalized = item.get("raw_savings", {}), item.get("normalized_savings", {})
        value, spread = normalized.get("m3"), item.get("uncertainty_m3")
        normalized_cost = item.get("normalized_savings_cost")
        lines.append(f"Сравнение: {before} и {after}")
        lines.append(f"Исходная разница: {_gas_value(raw.get('m3'), 'м³')} "
                     f"({_gas_value(raw.get('pct'), '%')})")
        lines.append(f"Нормализованное изменение: {_volume_and_cost(value, normalized_cost)} "
                     f"({_gas_value(normalized.get('pct'), '%')})")
        actual_costs = item.get("actual_costs")
        if isinstance(actual_costs, dict):
            before_cost = _cost_value(actual_costs.get("before")) or "Стоимость неизвестна"
            after_cost = _cost_value(actual_costs.get("after")) or "Стоимость неизвестна"
            lines.append(f"Фактическая стоимость: до {before_cost}; после {after_cost}.")
        if isinstance(normalized_cost, dict):
            lines.append("Денежный эквивалент изменения рассчитан в тарифах периода после изменения.")
        if isinstance(value, (int, float)) and isinstance(spread, (int, float)):
            lines.append(f"Диапазон эффекта: {_gas_value(value-spread, 'м³')} — "
                         f"{_gas_value(value+spread, 'м³')}; не вероятностный интервал.")
        effect = str(item.get("effect_status", "unknown"))
        lines.append("Статус эффекта: " + labels.get(effect, effect))
        provenance = item.get("provenance", {})
        lines.append("Расход после изменения: " + ("оценён замороженной моделью" if provenance.get('model_only')
                     else "проверен независимым показанием счётчика"))
        if provenance.get('extrapolated'):
            lines.append("Условия вне диапазона обучения; экономия не подтверждена.")
        if provenance.get('base_temperature_c') is not None:
            lines.append(f"База градусо-часов: {_gas_value(provenance['base_temperature_c'], '°C')}")
        for key, label in (("assumptions", "Допущения"), ("confounders", "Смешивающие факторы"),
                           ("diagnostics", "Ограничения проверки")):
            if item.get(key):
                lines.append(label + ": " + "; ".join(str(v) for v in item[key]))
        lines.append("Причинность по одному сравнению не доказана.")
    return lines


def gas_savings_section(report: Report) -> str:
    lines = gas_savings_text(report)
    if not lines:
        return ""
    return ('<section class="full-width gas-savings"><h2>Экономия газа</h2>'
            + "".join(f"<p>{esc(line)}</p>" for line in lines if line != "Экономия газа") + "</section>")


def gas_cost_comparisons_text(report: Report) -> list[str]:
    """Expose actual historical costs separately from normalized gas effects."""
    lines: list[str] = []
    interventions = report.context.get("intervention_outcomes")
    periods = report.context.get("period_comparisons")
    items = [
        *(interventions if isinstance(interventions, list) else []),
        *(periods if isinstance(periods, list) else []),
    ]
    for item in items:
        if not isinstance(item, dict):
            continue
        comparison = item.get("gas_cost_comparison")
        if not isinstance(comparison, dict):
            continue
        before = _cost_value(comparison.get("before")) or "Стоимость неизвестна"
        after = _cost_value(comparison.get("after")) or "Стоимость неизвестна"
        change = _cost_value(comparison.get("actual_change")) or "Стоимость неизвестна"
        lines.append(f"{item.get('label', 'Сравнение')}: до {before}; после {after}; изменение {change}.")
        for matched in item.get("matched_windows", []):
            if not isinstance(matched, dict):
                continue
            matched_cost = matched.get("gas_cost_comparison")
            if not isinstance(matched_cost, dict):
                continue
            effect = matched_cost.get("volume_effect_cost")
            if not isinstance(effect, dict) or effect.get("status") != "available":
                continue
            lines.append(
                "Разница расхода сопоставимых суток: "
                + _volume_and_cost(effect.get("volume_m3"), effect)
                + "; денежный эквивалент в тарифах оцениваемых суток."
            )
    return lines


def gas_cost_comparisons_section(report: Report) -> str:
    lines = gas_cost_comparisons_text(report)
    if not lines:
        return ""
    return ('<section class="full-width gas-cost-comparisons"><h2>Стоимость в сравниваемых периодах</h2>'
            '<p>Фактические суммы рассчитаны по тарифам каждого периода.</p>'
            + "".join(f"<p>{esc(line)}</p>" for line in lines) + "</section>")


def kpis(report: Report) -> str:
    metrics = {m.name: m for m in report.metrics}

    target_value, target_coverage = period_target(report)
    is_period = report.kind in {"weekly", "monthly", "seasonal"}

    def metric(name: str, unit: str) -> str:
        if name not in metrics:
            return "Нет данных"
        value = metrics[name].value
        return str(int(value)) if not unit and value.is_integer() else number(value, unit)

    gas = report.context.get("gas")
    gas = gas if isinstance(gas, dict) else {}
    flame_hours = gas.get("flame_hours")
    heating_hours = gas.get("heating_flame_hours")
    dhw_hours = gas.get("dhw_flame_hours")
    flame_total = (
        float(flame_hours) if isinstance(flame_hours, (int, float)) and not isinstance(flame_hours, bool)
        else None
    )
    heating_total = (
        float(heating_hours) if isinstance(heating_hours, (int, float)) and not isinstance(heating_hours, bool)
        else None
    )
    dhw_total = (
        float(dhw_hours) if isinstance(dhw_hours, (int, float)) and not isinstance(dhw_hours, bool)
        else None
    )

    def burner_time(value: float | None) -> str:
        if value is None or not math.isfinite(value) or value < 0:
            return "Нет данных"
        minutes = round(value * 60)
        return f"{minutes} мин" if minutes < 60 else number(value, "ч")

    def burner_share(value: float | None) -> str:
        if (
            value is None or flame_total is None or not math.isfinite(value)
            or not math.isfinite(flame_total) or flame_total <= 0
        ):
            return "Нет данных"
        return compact_percent(value / flame_total * 100)

    starts = metric("burner_starts", "")
    starts_label = ""
    if "burner_starts" in metrics:
        count = int(metrics["burner_starts"].value)
        word = ("запусков" if 11 <= count % 100 <= 14 else "запуск" if count % 10 == 1
                else "запуска" if 2 <= count % 10 <= 4 else "запусков")
        starts_label = f"{starts} {word}"
    heating_subtitle = " · ".join(
        text for text in (
            starts_label,
            burner_share(heating_total) if heating_total is not None else "",
        ) if text
    )
    dhw_subtitle = f"{burner_time(dhw_total)} · {burner_share(dhw_total)}" if dhw_total is not None else ""

    values = [
        ("Комната · средняя", metric("mean_temperature_c", "°C"), ""),
        (
            "Цель · средняя за период" if is_period else "Цель · на конец периода",
            number(target_value, "°C"), "",
        ),
        ("Улица · средняя", metric("outdoor_mean_temperature_c", "°C"), ""),
        ("Качество данных", number(report.quality.score * 100, "%"), ""),
        ("Отопление · горелка", burner_time(heating_total), heating_subtitle),
        ("ГВС · догревы", metric("dhw_episode_count", ""), dhw_subtitle),
    ]
    return (
        '<section class="kpi-grid" aria-label="Ключевые показатели">'
        + "".join(
            f'<div class="kpi"><span>{esc(label)}</span><strong>{esc(value)}</strong>'
            + (f'<small>По {target_coverage:g}% периода</small>'
               if index == 1 and is_period and target_value is not None
               and target_coverage is not None and target_coverage < 99 else "")
            + (f'<small title="Доля от общего времени работы горелки">{esc(subtitle)}</small>'
               if subtitle else "")
            + "</div>" for index, (label, value, subtitle) in enumerate(values)
        )
        + gas_distribution_card(gas, selected_total=selected_season_gas_total(report))
        + reliability(report)
        + "</section>"
    )


def gas_distribution_card(gas: dict[str, Any], *, selected_total: dict[str, Any] | None = None) -> str:
    """Show purpose allocation only when every part has a real model denominator."""
    status = str(gas.get("status") or "unknown")
    from_months = _gas_from_months(gas)
    mixed_scope = gas.get("scope") == "mixed" and not from_months
    if from_months:
        selected_total = None
    selected_volume = selected_total.get("volume_m3") if selected_total else None
    selected_valid = (
        isinstance(selected_volume, (int, float)) and not isinstance(selected_volume, bool)
        and math.isfinite(selected_volume) and selected_volume >= 0
    )
    meter_volume = _gas_value(selected_volume, "м³") if selected_valid else (
        "Разные источники" if mixed_scope else
        _gas_value(gas.get("volume_m3"), "м³") if status != "unknown" else "Нет данных"
    )
    split = gas.get("purpose_split")
    validation_label = (
        "сумма дневных значений" if selected_valid else
        "разные источники по дням" if mixed_scope else
        "по счётчику" if status == "measured" else validation_summary(gas)
    )
    validation_tooltip = (
        "Сумма сохранённых дневных значений. Качество и состав охвата указаны в подробностях."
        if selected_valid else
        "Дневные суммы имеют разный охват. Они показаны отдельно без общего итога."
        if mixed_scope else
        "Объём измерен счётчиком за весь интервал между показаниями. "
        "Проверка модели приведена в подробностях о газе."
        if status == "measured" else VALIDATION_NOTE
    )
    if isinstance(gas.get("aggregation"), dict) and not mixed_scope and not selected_valid:
        validation_label = validation_summary(gas)
        validation_tooltip = "Сумма сохранённых дневных оценок. Дни без оценки указаны как пропуски."
    money = _cost_value(gas.get("cost")) if status != "unknown" and not mixed_scope and not selected_valid else None
    money_html = (
        f'<span class="gas-kpi-value gas-kpi-money">· {esc(money)}</span>'
        if money and money != "Стоимость неизвестна" else ""
    )
    reliability_badge = (
        f' <span class="gas-reliability" title="{esc(validation_tooltip)}">({esc(validation_label)})</span>'
        if not from_months else ""
    )
    heading = (
        f'<div class="gas-kpi-total"><span>Расход газа{reliability_badge}</span>'
        f'<strong><span class="gas-kpi-value">{esc(meter_volume)}</span>'
        + (f' {money_html}' if money_html else '')
        + '</strong></div>'
    )

    def render(distribution: str = "") -> str:
        return (
            f'<section class="kpi gas-kpi kpi-gas-strip">{heading}{distribution}'
            '</section>'
        )

    scope_lines = [] if selected_valid else gas_scope_totals(gas)

    def scope_summary() -> str:
        if not scope_lines:
            return ""
        return ('<div class="gas-scope-totals"><p>' + esc(scope_lines[0]) + '</p><ul>'
                + "".join(f"<li>{esc(line)}</li>" for line in scope_lines[1:])
                + "</ul></div>")

    if mixed_scope and selected_valid:
        return render(scope_summary())

    if not isinstance(split, dict):
        return render(scope_summary())

    def valid(value: Any) -> TypeGuard[float]:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0

    def model_volume(value: float) -> str:
        return f"{value:.2f}".replace(".", ",") + " м³"

    components = split.get("components")
    total, gap = split.get("total_modelled_m3"), split.get("unallocated_m3")
    values = {}
    for key in ("heating", "dhw", "purpose_unknown"):
        item = components.get(key) if isinstance(components, dict) else None
        values[key] = item.get("volume_m3") if isinstance(item, dict) else None
    if valid(total) and total == 0:
        return render(
            scope_summary() + '<p class="gas-distribution-unavailable">Распределение по модели: 0,00 м³</p>'
        )
    if not (
        split.get("status") in {"estimated", "measured", "extrapolated"}
        and valid(total) and total > 0 and valid(gap) and all(valid(value) for value in values.values())
    ):
        return render(
            scope_summary() + '<p class="gas-distribution-unavailable">Распределение по модели: Нет данных</p>'
        )

    heating, dhw, purpose_unknown = values["heating"], values["dhw"], values["purpose_unknown"]
    assert valid(heating) and valid(dhw) and valid(purpose_unknown) and valid(gap)
    denominator = total
    unknown = purpose_unknown + gap
    if not math.isclose(heating + dhw + unknown, denominator, rel_tol=1e-6, abs_tol=1e-9):
        return render(
            '<p class="gas-distribution-unavailable">Распределение по модели: Нет данных</p>'
        )
    parts = (("Отопление", heating, "heat"), ("ГВС", dhw, "dhw"),
             ("Не определено", unknown, "unknown"))
    aria = "; ".join(f"{label} {compact_percent(value / denominator * 100)}" for label, value, _ in parts)
    bars = "".join(
        f'<span class="gas-bar-{css}" style="width:{value / denominator * 100:.6f}%"></span>'
        for _, value, css in parts
    )
    legend = "".join(
        f'<span><i class="gas-swatch gas-swatch-{css}"></i>{esc(label)} <b>{esc(model_volume(value))} · '
        f'{compact_percent(value / denominator * 100)}</b></span>'
        for label, value, css in parts
    )
    model_label = "Распределение расхода"
    aria_label = f"{aria}. Знаменатель: {_gas_value(denominator, 'м³')} по модели."
    return render(
        scope_summary() + '<div class="gas-distribution">'
        f'<span class="gas-distribution-label">{esc(model_label)}</span>'
        f'<div class="gas-distribution-bar" role="img" aria-label="{esc(aria_label)}">{bars}</div>'
        f'<div class="gas-distribution-legend">{legend}</div></div>'
    )


def zont_connection_label(context: Mapping[str, Any]) -> str | None:
    if context.get("probable_battery_depletion") is True:
        return "вероятное отключение: разряд резервного питания"
    return {
        "pending": "связь потеряна; ожидаем восстановления",
        "lost": "устройство потеряно: нет связи более 2 ч",
        "awaiting_telemetry": "связь восстановлена; ожидаем телеметрию",
    }.get(str(context.get("connection_state")))


def reliability(report: Report) -> str:
    statuses = []
    by_name = {metric.name: metric for metric in report.metrics}
    for key in ("zont_uptime_seconds", "boiler_uptime_seconds"):
        metric = by_name.get(key)
        if metric is None:
            label = "ZONT" if key.startswith("zont") else "Котёл"
            zont_context = report.context.get("reliability", {}).get("zont", {})
            connection_label = zont_connection_label(zont_context) if key.startswith("zont") else None
            statuses.append(
                '<span class="uptime-unknown"><i class="uptime-dot"></i>'
                f'{label} · {esc(connection_label or "статус неизвестен")} · аптайм: нет данных</span>'
            )
            continue
        name = "ZONT" if metric.name.startswith("zont") else "Котёл"
        online = metric.context.get("online")
        status = "на связи" if online is True else "не на связи" if online is False else "статус неизвестен"
        status_class = "uptime-online" if online is True else "uptime-offline" if online is False else "uptime-unknown"
        data_missing = metric.context.get("data_fresh") is False
        if data_missing:
            status = "нет свежих данных"
            status_class = "uptime-unknown"
        connection_label = zont_connection_label(metric.context) if key.startswith("zont") else None
        if connection_label:
            status = connection_label
            status_class = "uptime-unknown"
        seconds = metric.value
        duration = (
            f"{int(seconds // 86400)} дн."
            if seconds >= 86400
            else f"{int(seconds // 3600)} ч"
            if seconds >= 3600
            else f"{int(seconds // 60)} мин"
        )
        if data_missing or connection_label:
            duration = "нет данных"
        statuses.append(
            f'<span class="{status_class}"><i class="uptime-dot"></i>{esc(name)} · {esc(status)} · '
            f'аптайм {esc(duration)}</span>'
            + debug(metric.model_dump(), "Основание аптайма")
        )
    return '<footer class="kpi-uptime-row" aria-label="Статус и аптаймы">' + "".join(statuses) + "</footer>"


def timezone_note(report: Report) -> str:
    gas = report.context.get("gas", {})
    provenance = report.context.get("timezone_provenance") or (
        gas.get("timezone_provenance") if isinstance(gas, dict) else None
    )
    zone = ZoneInfo(report.timezone)
    offset = report.period_start.astimezone(zone).strftime("%z")
    label = timezone_label(report.timezone)
    if label == report.timezone:
        label = f"{label} · UTC{offset[:3]}:{offset[3:]}"
    if isinstance(provenance, dict) and provenance.get("timezone"):
        current = ZoneInfo(provenance["timezone"])
        same = all(moment.astimezone(zone).utcoffset() == moment.astimezone(current).utcoffset()
                   for moment in (report.period_start, report.period_end))
        if same and provenance.get("source") == "zont":
            return f"Часовой пояс: {label} · настройки ZONT"
        if same and provenance.get("source") == "configuration_fallback":
            return f"Часовой пояс: {label} · резервная настройка ZontAnalyzer; пояс ZONT не определён"
    return f"Часовой пояс: {label} · сохранён при расчёте отчёта"


LEGACY_DUTY_METRICS = {"burner_duty_cycle_pct", "dhw_burner_duty_cycle_pct"}


def burner_usage_rows(report: Report) -> list[tuple[str, str]]:
    from zont_analyzer.analytics.burner_usage import burner_usage

    gas = report.context.get("gas")
    if not isinstance(gas, dict):
        return []
    usage = burner_usage(gas, (report.period_end - report.period_start).total_seconds() / 3600)
    flame = gas.get("flame_hours")
    value = (
        f"{_gas_value(flame, 'ч')} за {number(usage['period_hours'], 'ч')} периода; "
        f"{_gas_value(usage['flame_pct'], '%')} от всего периода"
        if usage["flame_pct"] is not None else "Нет данных о горении"
    )
    rows = [("Время работы горелки", value)]
    for key, label in (("heating", "Доля горения на отопление"),
                       ("dhw", "Доля горения на ГВС"),
                       ("purpose_unknown", "Доля горения с неопределённым назначением")):
        percent = usage[f"{key}_flame_pct"]
        share = (f"{_gas_value(percent, '%')} от времени горения"
                 if percent is not None else "Не применимо: горения не было" if flame == 0 else "Нет данных")
        rows.append((label, f"{share}; {_gas_value(gas.get(f'{key}_flame_hours'), 'ч')}"))
    unknown = usage["unobserved_hours"]
    if unknown is None or unknown > 1 / 3600:
        rows.append(("Пробелы наблюдения за горелкой",
                     f"{_gas_value(unknown, 'ч')}. Указано только наблюдавшееся горение; "
                     "в пробелах работа горелки неизвестна. Доли по назначению относятся к наблюдавшемуся горению."))
    return rows


def metric_groups(report: Report, missing_mttr: str | None) -> str:
    from .renderers import _metric_display, _metric_label

    groups: dict[str, list[str]] = {k: [] for k in (
        "Комфорт и отопление", "ГВС", "Взаимодействие ГВС и отопления", "Котёл и горелка",
        "Погода", "Надёжность", "Качество данных", "Другие показатели",
    )}
    interaction_metrics = {
        "dhw_concurrent_or_ambiguous_time_pct", "dhw_confirmed_heating_pause_count",
        "dhw_mean_confirmed_heating_pause_minutes", "dhw_mean_heating_return_delay_minutes",
        "dhw_long_heating_return_count", "dhw_residual_heat_return_count", "dhw_long_hot_flow_tail_count",
    }
    for m in report.metrics:
        if m.name in LEGACY_DUTY_METRICS:
            continue
        group = (
            "Взаимодействие ГВС и отопления" if m.name in interaction_metrics
            else "Надёжность" if any(t in m.name for t in ("uptime", "mtbf", "mttr", "mtbr"))
            else "Качество данных" if any(t in m.name for t in ("quality", "coverage", "noise", "unconfirmed"))
            else "Погода" if m.name.startswith("outdoor_")
            else "ГВС" if m.name.startswith("dhw_")
            else "Комфорт и отопление" if m.context.get("activity_scope") == "space_heating_only"
            or any(t in m.name for t in ("temperature", "target", "degree_hours"))
            else "Котёл и горелка" if m.name in {
                "burner_starts", "burner_starts_per_hour", "short_cycle_share_pct", "median_burner_cycle_minutes",
            }
            else "Другие показатели"
        )
        value, unit = _metric_display(m)
        if unit != "дд:чч:мм":
            value, unit = number(m.value), {"celsius": "°C", "minutes": "мин", "percent": "%"}.get(unit, unit)
        groups[group].append(
            f'<tr><th scope="row">{esc(_metric_label(m.name, m.context))}'
            + debug(m.model_dump(), "Метрика / evidence")
            + f"</th><td>{esc(value)} {esc(unit)}</td></tr>"
        )
    for label, value in burner_usage_rows(report):
        groups["Котёл и горелка"].append(
            f'<tr><th scope="row">{esc(label)}</th><td>{esc(value)}</td></tr>'
        )
    if missing_mttr:
        groups["Надёжность"].append(
            f'<tr><th scope="row">MTTR котельного сервиса</th><td>Нет достоверных данных. {esc(missing_mttr)}</td></tr>'
        )
    groups["Качество данных"].append(
        f'<tr><th scope="row">Покрытие периода</th><td>{number(report.quality.coverage_pct, "%")}</td></tr>'
    )
    return (
        '<section id="metrics"><h2>Подробные метрики</h2>'
        + "".join(
            f'<details class="metric-group"><summary>{name}</summary>'
            f'<table><tbody>{"".join(rows)}</tbody></table></details>'
            for name, rows in groups.items()
            if rows
        )
        + gas_period_card(report)
        + "</section>"
    )


def timeline(report: Report) -> str:
    from .event_highlights import is_routine, rank_events
    from .renderers import _event_label

    significant: list[str] = []
    routine: list[str] = []
    for ranked in rank_events(report.events, period_kind=report.kind):
        e = ranked.event
        time = e.started_at.astimezone(ZoneInfo(report.timezone)).strftime(
            "%H:%M" if report.kind == "daily" else "%d.%m %H:%M"
        )
        duration = f" · {number(ranked.total_duration_minutes, 'мин')}" if ranked.total_duration_minutes else ""
        repetitions = (
            (" суммарно" if duration else "") + f" · Эпизодов: {ranked.count}"
            if ranked.count > 1 else ""
        )
        row = (
            f"<li><time>{time}</time><div><strong>{esc(_event_label(e.kind))}</strong>"
            f'<span>{esc(duration + repetitions)}</span><span class="event-severity">'
            f"{ {'info': '', 'warning': 'Требует внимания', 'critical': 'Критическое событие'}[e.severity] }</span>"
            + debug(
                [item.model_dump() for item in ranked.events] if ranked.count > 1 else e.model_dump(),
                "События группы / evidence" if ranked.count > 1 else "Событие / evidence",
            )
            + "</div></li>"
        )
        (routine if is_routine(ranked) else significant).append(row)
    visible = "".join(significant[:8])
    more = significant[8:]
    return (
        '<section id="events"><h2>Значимые события</h2>'
        '<p class="chart-note">По важности: сбои, предупреждения и длительные отклонения.'
        + (" Повторы объединены; дата — наиболее значимый эпизод." if report.kind in {"weekly", "monthly"} else "")
        + '</p><ol class="timeline">'
        + (visible or "<li>Значимые события за период не зарегистрированы.</li>")
        + "</ol>"
        + (
            f'<details><summary>Ещё {len(more)} значимых событий</summary>'
            f'<ol class="timeline">{"".join(more)}</ol></details>'
            if more
            else ""
        )
        + (
            '<details class="technical-events"><summary>Остальные события и штатные эпизоды</summary>'
            f'<ol class="timeline">{"".join(routine)}</ol></details>'
            if routine
            else ""
        )
        + "</section>"
    )


def sensors(report: Report) -> str:
    context = report.context.get("sensors", {})
    rows = []
    for key, value in context.items() if isinstance(context, dict) else []:
        for item in value if isinstance(value, list) else [value]:
            if not isinstance(item, dict) or not item.get("display_name"):
                continue
            role = (
                "контроль отопления"
                if key == "control_temperature"
                else {
                    "humidity": "влажность",
                    "return_temperatures": "обратка",
                    "room_temperatures": "комната",
                    "technical_temperatures": "техническое помещение",
                }.get(key, "")
            )
            rows.append(
                f"<li><strong>{esc(item['display_name'])}</strong> <span>{role}</span>"
                + debug(item, "Источник датчика")
                + "</li>"
            )
    return (
        '<details class="sensor-list"><summary>Датчики и источники</summary><p>Доступные датчики; '
        'текущие измерения не входят в этот список источников.</p><ul>'
        + "".join(rows)
        + "</ul></details>"
        if rows
        else ""
    )


def quality(report: Report) -> str:
    q = report.quality
    title = "Данные подходят для оценки" if q.score >= 0.8 else "Качество измерений ограничено"
    reasons = []
    if q.coverage_pct < 95:
        reasons.append("В периоде есть пропуски измерений; часть динамики неизвестна.")
    if "large_gap" in q.flags:
        reasons.append(
            "Наибольший интервал между показаниями: "
            + number(q.max_gap_seconds / 60, "мин") + ". Динамика внутри пропуска неизвестна."
        )
    if q.implausible_jumps:
        reasons.append("Есть подозрительные скачки температуры.")
    if q.score < 0.8 and not reasons:
        reasons.append("Полноты и достоверности измерений недостаточно для уверенной оценки всей динамики.")
    dhw = report.context.get("dhw_interaction", {})
    dhw_q = dhw.get("data_quality", {}) if isinstance(dhw, dict) else {}
    dhw_warning = ""
    if isinstance(dhw_q, dict) and isinstance(dhw_q.get("score"), (int, float)) and dhw_q["score"] < .8:
        dhw_warning = ('<h3>Качество измерения ГВС ограничено</h3>'
                       '<p>Температурный ряд ГВС имеет ограничения; выводы о динамике нагрева '
                       'менее уверенные. Качество: ' + number(dhw_q["score"] * 100, "%") + '.</p>'
                       + debug(dhw_q, "Качество ГВС / исходные показатели"))
    return (
        f'<section class="quality"><h2>{title}</h2><p>{esc(" ".join(reasons))}</p>'
        f"<p>Качество: {number(q.score * 100, '%')} · покрытие: {number(q.coverage_pct, '%')}</p>"
        + dhw_warning
        + debug(q.model_dump(), "Качество / исходные показатели")
        + "</section>"
    )
