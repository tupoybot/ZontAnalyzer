"""Season pages use the observations retained in the completed daily reports."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from html import escape
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from zont_analyzer.domain import Report

from . import presentation as ui
from .charts import render_charts

SEASON_STYLE = """
.season-temperature,.season-months{min-width:0;padding:16px;background:#fff;border:1px solid #dfe7ef;border-radius:12px}
.season-temperature h2,.season-months h2{margin-top:0}
.season-temperature .report-charts{margin-block:12px}
.season-summary{white-space:pre-line;overflow-wrap:anywhere}
.season-table-scroll{max-width:100%;overflow-x:auto}
.season-table{width:100%;min-width:39rem;border-collapse:collapse}
.season-table th,.season-table td{text-align:left;padding:.6rem;border-bottom:1px solid #dfe7ef;vertical-align:top}
.season-table caption{text-align:left;padding-bottom:.5rem;color:#536075}
.season-table small{display:block;color:#536075}
.season-day-table{margin-top:.8rem}
.season-day-table .season-table{min-width:0}
"""

_TEMPERATURES = (
    ("room", "control_temperature", "Дома"),
    ("target", "target_temperature", "Уставка"),
    ("outdoor", "outdoor_temperature", "На улице"),
)
_MONTHS = ("январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
           "ноябрь", "декабрь")


def seasonal_overview(report: Report) -> dict[str, Any] | None:
    data = report.context.get("seasonal_overview")
    if report.kind == "seasonal" and isinstance(data, dict) and isinstance(data.get("days"), list):
        return data
    return None


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _value(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _number(value: Any, suffix: str) -> str:
    return escape(ui.number(value, suffix)) if _value(value) else "—"


def _days(overview: dict[str, Any]) -> list[tuple[date, dict[str, Any]]]:
    dated = {day: row for row in overview["days"] if isinstance(row, dict) and (day := _date(row.get("day")))}
    return sorted(dated.items())


def season_has_closed_days(report: Report) -> bool:
    overview = seasonal_overview(report)
    return overview is not None and any(row.get("included") is True for _, row in _days(overview))


def season_chart_data(report: Report) -> dict[str, Any] | None:
    overview = seasonal_overview(report)
    if overview is None:
        return None
    rows = _days(overview)
    if not any(row.get("included") is True for _, row in rows):
        return None
    timezone = ZoneInfo(report.timezone)
    series = {}
    for key, role, label in _TEMPERATURES:
        points: list[dict[str, Any]] = []
        previous: date | None = None
        segment = None
        for day, row in rows:
            value = row.get(key + "_c")
            if row.get("included") is not True or not _value(value):
                continue
            at = datetime.combine(day, time(12), timezone)
            if not report.period_start <= at < report.period_end:
                continue
            current = row.get(key + "_segment")
            gap = previous is not None and (day != previous + timedelta(days=1) or current != segment)
            points.append({"timestamp": at.isoformat(), "value": value, "gap_before": gap})
            previous, segment = day, current
        if points:
            series[role] = {"label": label, "unit": "°C", "points": points}
    return {"timezone": report.timezone, "resolution": "daily", "gap_policy": "explicit", "series": series}


def render_season_summary(report: Report) -> str:
    notice = ui.ai_freshness_notice(report)
    correction = f'<p class="gas-period-stale" role="status">{escape(notice)}</p>' if notice else ""
    title = "Сохранённый анализ ИИ" if report.ai_used and notice else (
        "Анализ ИИ за сезон" if report.ai_used else "Расчётное резюме сезона"
    )
    without_ai = (
        '<p class="muted">Интерпретация ИИ для этого отчёта пока не сформирована.</p>' if not report.ai_used else ""
    )
    return (
        f'<section class="hero info" aria-labelledby="season-title"><h1 id="season-title">{title}</h1>'
        f'{correction}<p class="lead season-summary">{escape(report.summary)}</p>{without_ai}</section>'
    )


def render_season_temperature(report: Report, legacy_chart: dict[str, Any] | None) -> str:
    overview = seasonal_overview(report)
    daily_chart = season_chart_data(report)
    if overview is None or daily_chart is None:
        chart = render_charts(report, legacy_chart, panel_ids=("climate",))
        note = ("Для этой версии отчёта сводка по дням ещё не сохранена." if overview is None
                else "В этом периоде пока нет завершённых суточных отчётов. Ниже доступны отдельные наблюдения.")
        return ('<section class="season-temperature" aria-labelledby="season-temperature-title">'
                '<h2 id="season-temperature-title">Температура за сезон</h2>'
                f'<p class="muted">{note}</p>' + chart + '</section>')
    rows = _days(overview)
    included = overview.get("included_days")
    if type(included) is not int:
        included = sum(row.get("included") is True for _, row in rows)
    expected = overview.get("expected_days")
    if type(expected) is not int:
        expected = len(rows)
    dates = (f"{rows[0][0]:%d.%m.%Y} — {rows[-1][0]:%d.%m.%Y}. " if rows else "")
    chart = render_charts(report, daily_chart, panel_ids=("climate",))
    table_rows = []
    for day, row in rows:
        values = [row.get(key + "_c") if row.get("included") is True else None for key, _, _ in _TEMPERATURES]
        cells = "".join(f"<td>{_number(value, '°C')}</td>" for value in values)
        table_rows.append(f'<tr><th scope="row">{day:%d.%m.%Y}</th>{cells}</tr>')
    table = ('<details class="season-day-table"><summary>Температура по дням, таблица</summary>'
             '<div class="season-table-scroll" tabindex="0" role="region" aria-label="Суточные температуры">'
             '<table class="season-table"><thead><tr><th scope="col">День</th>'
             '<th scope="col">Дома</th><th scope="col">Уставка</th><th scope="col">На улице</th>'
             f'</tr></thead><tbody>{"".join(table_rows)}</tbody></table></div></details>') if rows else ""
    return (
        '<section class="season-temperature" aria-labelledby="season-temperature-title">'
        '<h2 id="season-temperature-title">Температура по дням</h2>'
        f'<p class="season-coverage">{dates}Сохранённые суточные отчёты есть за {included} из {expected} дней.</p>'
        '<p class="chart-note">Точки показывают средние значения за доступные часы дня из суточных отчётов. '
        'Линия соединяет соседние дни и прерывается при пропуске или смене источника.</p>'
        f'{chart}{table}</section>'
    )


def _period_temperature(month: dict[str, Any], field: str) -> str:
    if month.get(field + "_mixed_sources") is True:
        return "— <small>Менялся источник</small>"
    value = _number(month.get(field + "_c"), "°C")
    coverage = month.get(field + "_coverage_pct")
    return value + (f"<small>Покрытие {_number(coverage, '%')}</small>" if _value(coverage) else "")


def _month_gas(month: dict[str, Any]) -> str:
    lines = ui.selected_gas_total_lines({
        "volume_m3": month.get("gas_volume_m3"),
        "included_days": month.get("gas_included_days"),
        "expected_days": month.get("expected_days"),
        "accuracy": month.get("gas_accuracy"),
        "scope_totals": month.get("gas_totals"),
    })
    if not lines:
        return "—"
    return f"<strong>{escape(lines[0])}</strong>" + "".join(f"<small>{escape(line)}</small>" for line in lines[1:])


def _month_bounds(month: dict[str, Any], timezone: str) -> str:
    try:
        start = datetime.fromisoformat(month["start"])
        end = datetime.fromisoformat(month["end"])
    except (KeyError, TypeError, ValueError):
        return ""
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        return ""
    zone = ZoneInfo(timezone)
    first = start.astimezone(zone)
    last = (end - timedelta(microseconds=1)).astimezone(zone)
    return f"<small>{first:%d.%m} — {last:%d.%m}</small>"


def render_season_months(report: Report) -> str:
    overview = seasonal_overview(report)
    if overview is None or not isinstance(overview.get("months"), list):
        return ""
    rows = []
    for month in overview["months"]:
        key = month.get("month") if isinstance(month, dict) else None
        day = _date(key + "-01") if isinstance(key, str) else None
        if day is None:
            continue
        included = month.get("included_days")
        expected = month.get("expected_days")
        days = f"{included} из {expected}" if type(included) is int and type(expected) is int else "—"
        gas = _month_gas(month)
        values = "".join(f"<td>{_period_temperature(month, field)}</td>" for field, _, _ in _TEMPERATURES)
        heating = _number(month.get("heating_flame_hours"), "ч")
        heating_days = month.get("heating_days")
        if type(heating_days) is int:
            heating += f"<small>Наблюдения за {heating_days} дн.</small>"
        period = _month_bounds(month, report.timezone)
        rows.append(f'<tr><th scope="row">{_MONTHS[day.month - 1].capitalize()} {day.year}{period}</th>'
                    f'<td>{days}</td>{values}<td>{heating}</td><td>{gas}</td></tr>')
    if not rows:
        return ""
    return (
        '<section class="season-months full-width" aria-labelledby="season-months-title">'
        '<h2 id="season-months-title">Итоги по месяцам</h2>'
        '<div class="season-table-scroll" tabindex="0" role="region" aria-label="Сравнение месяцев">'
        '<table class="season-table"><caption>Средние температуры, время работы горелки на отопление и расход газа '
        'по сохранённым дням. Прочерк означает отсутствие сопоставимого значения. Сумма газа включает одно '
        'выбранное значение за день.</caption><thead><tr><th scope="col">Месяц</th><th scope="col">Дни</th>'
        '<th scope="col">Дома</th><th scope="col">Уставка</th><th scope="col">На улице</th>'
        '<th scope="col">Горелка на отопление</th><th scope="col">Газ</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div></section>'
    )
