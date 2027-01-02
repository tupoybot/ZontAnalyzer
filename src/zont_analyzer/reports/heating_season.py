"""Standalone publication of the observed heating season."""

from __future__ import annotations

from datetime import date, timedelta
from html import escape
from math import isfinite
from typing import Any

from .renderers import _ARCHIVE_NAVIGATION_SCRIPT, archive_navigation
from .theme import STYLE
from .timezone_labels import timezone_label

_HEATING_STYLE = """
.archive-day-actions{flex-wrap:wrap}
.heating-report{display:grid;gap:20px}
.heating-report .hero h1{margin-top:0}
.heating-status{color:var(--accent);font-weight:700;margin-bottom:8px}
.heating-boundaries{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr));
gap:12px;margin:20px 0 0}
.heating-boundaries>div{padding:14px 16px;border:1px solid var(--border);border-radius:8px;background:var(--elevated)}
.heating-boundaries dt{color:var(--secondary);font-size:14px}
.heating-boundaries dd{margin:2px 0 0;font-size:clamp(16px,2.4vw,20px);font-weight:650;overflow-wrap:anywhere}
.heating-boundaries time{white-space:nowrap}
.heating-boundaries small{display:block;margin-top:3px;font-weight:400}
.heating-card{min-width:0;background:var(--surface);border:1px solid var(--border);border-radius:12px;
padding:clamp(16px,3vw,26px)}
.heating-card h2{margin-bottom:10px}
.heating-note{color:var(--secondary);font-size:14px;max-width:76ch}
.heating-card figure{margin:16px 0 0}
.heating-scroll{overflow-x:auto;border:1px solid var(--border);border-radius:8px}
.heating-scroll:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.heating-plot{background:var(--elevated);width:fit-content;max-width:100%;margin-inline:auto}
.heating-plot svg{display:block;max-width:none}
.heating-plot text{fill:var(--secondary);font:13px system-ui,sans-serif}
.heating-grid{stroke:var(--border);vector-effect:non-scaling-stroke}
.heating-threshold{stroke:var(--warning);stroke-dasharray:3 3;vector-effect:non-scaling-stroke}
.heating-bar{fill:var(--accent)}
.heating-range{fill:var(--accent);opacity:.2}
.heating-partial{fill:url(#heating-pattern);stroke:var(--muted);vector-effect:non-scaling-stroke}
.heating-plot .heating-missing{font-size:15px;font-weight:650;fill:var(--muted)}
.heating-tail{fill:var(--warning);fill-opacity:.12}
.heating-legend{display:flex;flex-wrap:wrap;gap:7px 18px;margin:12px 0;font-size:13px;color:var(--secondary)}
.heating-legend span{display:inline-flex;gap:7px;align-items:center}
.heating-legend i{width:12px;height:12px;flex:none;border-radius:2px}
.heating-key-bar{background:var(--accent)}
.heating-key-range{background:var(--accent);opacity:.2}
.heating-legend .heating-key-threshold{border-bottom:2px dashed var(--warning);border-radius:0}
.heating-key-gap{border:1px solid var(--muted);
background:repeating-linear-gradient(135deg,transparent 0 3px,var(--muted) 3px 4px)}
.heating-key-tail{background:var(--warning);opacity:.28}
.heating-table{table-layout:auto;min-width:640px}
.heating-table th{width:auto;font-weight:650;text-align:right}
.heating-table td{text-align:right}
.heating-table tr>:first-child{text-align:left;white-space:nowrap}
.heating-table .heating-table-text{text-align:left}
.heating-table thead{background:var(--elevated)}
.heating-table tbody tr:last-child>*{border-bottom:0}
.heating-table .heating-confirmation{background:var(--elevated)}
.heating-method ul{padding-left:22px;margin-bottom:0}
@media print{.heating-report{display:block}.heating-card{margin-top:15px;break-inside:avoid}
.heating-plot svg{max-width:100%;height:auto}.heating-table{min-width:0}}
"""

_STATUS = {
    "ongoing": "Сезон продолжается",
    "ended": "Окончание сезона установлено",
    "uncertain": "Границы сезона определены частично",
    "insufficient": "Недостаточно данных",
}
_WEEK = {
    "high": "От 10%",
    "low": "До 3%",
    "middle": "Между порогами",
    "missing": "Недостаточно наблюдений",
}


def _local_date(value: Any) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _time(value: Any, missing: str = "—", *, short: bool = False) -> str:
    day = _local_date(value)
    if day is None:
        return missing
    label = day.strftime("%d.%m" if short else "%d.%m.%Y")
    return f'<time datetime="{day.isoformat()}">{label}</time>'


def _num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def _format(value: Any) -> str:
    number = _num(value)
    return "—" if number is None else f"{number:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _duration(data: dict[str, Any]) -> str:
    days = data.get("duration_days")
    if _local_date(data.get("start")) and _local_date(data.get("end")) and type(days) is int and days >= 0:
        return f"{days} сут."
    return "Не определена"


def _observations(data: dict[str, Any]) -> tuple[str, int | None]:
    start, end = _local_date(data.get("observed_start")), _local_date(data.get("observed_end"))
    if start is None or end is None or start >= end:
        return "Период наблюдений недоступен", None
    last = end - timedelta(days=1)
    return f"{_time(start.isoformat())} — {_time(last.isoformat())}", (end - start).days


def _season_intro(data: dict[str, Any], status: str) -> str:
    if status == "insufficient":
        return (
            "Для установления начала нужны три недели подряд с долей отопления "
            "от 10% и достаточным покрытием. Доступные наблюдения пока не подтверждают такую последовательность."
        )
    if not _local_date(data.get("start")):
        confirmed = _local_date(data.get("start_confirmed_at"))
        message = f"Устойчивая работа отопления подтверждена {_time(confirmed.isoformat())}. " if confirmed else ""
        message += "Предшествующих данных недостаточно, чтобы установить дату начала сезона."
        end_confirmed = _local_date(data.get("end_confirmed_at"))
        if end_confirmed and not _local_date(data.get("end")):
            message += " Перед серией недель с низкой активностью также есть пропуск."
        return message
    if _local_date(data.get("end_confirmed_at")) and not _local_date(data.get("end")):
        return (
            "Снижение активности подтверждено тремя неделями подряд. "
            "В истории перед этой серией есть пропуск, поэтому дата окончания неизвестна."
        )
    if status == "ongoing":
        return "Пока нет трёх недель подряд с долей отопления до 3% включительно."
    if status == "uncertain":
        return "Доступные недели пока не позволяют подтвердить окончание сезона."
    return "Дата окончания совпадает с началом первой недели в подтверждённой серии низкой активности."


def _boundary(data: dict[str, Any], key: str, label: str, missing: str) -> str:
    value, confirmed = data.get(key), data.get(key + "_confirmed_at")
    note = ""
    if _local_date(confirmed):
        if _local_date(value):
            note = f"<small>Подтверждено {_time(confirmed)}</small>"
        elif key == "start" and _local_date(data.get("observed_start")):
            note = f"<small>Обогрев виден с {_time(data['observed_start'])}</small>"
        elif key == "end":
            note = f"<small>Снижение активности подтверждено {_time(confirmed)}</small>"
    return f"<div><dt>{label}</dt><dd>{_time(value, missing)}{note}</dd></div>"


def _confirmation_week(week: dict[str, Any], end: date | None) -> bool:
    start = _local_date(week.get("start"))
    return end is not None and start is not None and start >= end


def _chart(weeks: list[dict[str, Any]], end: date | None) -> str:
    width = max(440, 68 + len(weeks) * 44)
    left, right, top, bottom = 52, width - 16, 16, 193
    step = (right - left) / len(weeks)
    previous_label_month = None
    marks, labels = [], []
    for index, week in enumerate(weeks):
        day = _local_date(week.get("start"))
        center = left + (index + 0.5) * step
        month = (day.year, day.month) if day else None
        if month and month != previous_label_month:
            assert day is not None
            labels.append(f'<text x="{center:.1f}" y="218" text-anchor="middle">{day:%d.%m}</text>')
            previous_label_month = month
        value = _num(week.get("heating_pct"))
        height = (bottom - top) * min(100, max(0, value or 0)) / 100
        partial = value is None or week.get("state") == "missing"
        bar_width = min(step * .72, 32)
        bar_class = "heating-partial" if partial else "heating-bar"
        summary = "доля недоступна" if value is None else f"{_format(value)}% времени"
        upper = _num(week.get("upper_pct"))
        if value is not None and upper is not None and week.get("source") == "lower_bound":
            summary = f"от {_format(value)}% до {_format(upper)}% времени"
            top_edge = bottom - (bottom - top) * upper / 100
            marks.append(f'<rect class="heating-range" x="{center - bar_width / 2:.1f}" y="{top_edge:.1f}" '
                         f'width="{bar_width:.1f}" height="{max(0, bottom - height - top_edge):.1f}" rx="2">'
                         f'<title>{summary}</title></rect>')
        title = f"{day:%d.%m.%Y} · {summary}" if day else summary
        coverage = _format(week.get("coverage_pct"))
        title += ". Покрытие неизвестно" if coverage == "—" else f". Покрытие {coverage}%"
        if _confirmation_week(week, end):
            title += ". Подтверждение окончания"
        if value is None:
            marks.append(f'<text class="heating-missing" x="{center:.1f}" y="{bottom-8}" text-anchor="middle">'
                         f'<title>{title}</title>?</text>')
        else:
            marks.append(
                f'<rect class="{bar_class}" x="{center - bar_width / 2:.1f}" y="{bottom - height:.1f}" '
                f'width="{bar_width:.1f}" height="{height:.1f}" rx="2"><title>{title}</title></rect>'
            )
    grid = []
    for value in (0, 25, 50, 75, 100):
        y = bottom - (bottom - top) * value / 100
        grid.append(f'<line class="heating-grid" x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}"/>'
                    f'<text x="{left-8}" y="{y+4:.1f}" text-anchor="end">{value}%</text>')
    thresholds = []
    for value in (3, 10):
        y = bottom - (bottom - top) * value / 100
        thresholds.append(f'<line class="heating-threshold" x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}"/>')
    tail = ""
    if (first := next((index for index, week in enumerate(weeks) if _confirmation_week(week, end)), None)) is not None:
        x = left + first * step
        tail = f'<rect class="heating-tail" x="{x:.1f}" y="{top}" width="{right - x:.1f}" height="{bottom - top}"/>'
    tail_legend = '<span><i class="heating-key-tail"></i>Подтверждение окончания</span>' if tail else ""
    ranges = ('<span><i class="heating-key-range"></i>Возможная доля сверх минимума</span>'
              if any(w.get("source") == "lower_bound" for w in weeks) else "")
    return f"""<figure>
<div class="heating-scroll heating-plot" role="region" aria-label="График по неделям" tabindex="0">
<svg viewBox="0 0 {width} 234" width="{width}" height="234" role="img" aria-labelledby="heating-chart-title">
<title id="heating-chart-title">Доля времени отопления по неделям</title>
<defs><pattern id="heating-pattern" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
<path d="M1 0v6" stroke="var(--muted)" stroke-opacity=".55"/></pattern></defs>
{tail}{''.join(grid)}{''.join(marks)}{''.join(thresholds)}{''.join(labels)}
</svg></div>
<figcaption class="heating-legend">
<span><i class="heating-key-bar"></i>Подтверждённая доля отопления</span>{ranges}
<span><i class="heating-key-threshold"></i>Пороги 3% и 10%</span>
<span><i class="heating-key-gap"></i>Недостаточно наблюдений</span>{tail_legend}
</figcaption></figure>"""


def _weekly_table(weeks: list[dict[str, Any]], end: date | None) -> str:
    rows = []
    for week in weeks:
        confirmation = _confirmation_week(week, end)
        state = _WEEK.get(str(week.get("state")), _WEEK["missing"])
        if week.get("source") == "lower_bound":
            state += f" · верхняя оценка {_format(week.get('upper_pct'))}%"
        if confirmation:
            state += " · подтверждение окончания"
        cells = "".join(
            f"<td>{'≥ ' if week.get('source') == 'lower_bound' and key in ('heating_hours', 'heating_pct') else ''}"
            f"{_format(week.get(key))}</td>"
            for key in ("heating_hours", "flame_hours", "dhw_hours", "known_hours", "unknown_hours",
                        "heating_pct", "coverage_pct")
        )
        attrs = ' class="heating-confirmation"' if confirmation else ""
        rows.append(f'<tr{attrs}><th scope="row">{_time(week.get("start"))}</th>{cells}'
                    f'<td class="heating-table-text">{state}</td></tr>')
    return f"""<details><summary>Часы и покрытие по неделям</summary>
<div class="heating-scroll" role="region" aria-label="Таблица работы котла" tabindex="0">
<table class="heating-table"><thead><tr>
<th scope="col">Неделя с</th><th scope="col">Отопление, ч</th><th scope="col">Из них с пламенем, ч</th>
<th scope="col">Горячая вода, ч</th>
<th scope="col">Известное состояние, ч</th><th scope="col">Неизвестное состояние, ч</th>
<th scope="col">Доля отопления, %</th><th scope="col">Покрытие, %</th><th scope="col">Условие недели</th>
</tr></thead><tbody>{''.join(rows)}</tbody></table></div></details>"""


def _season_history(previous: list[dict[str, Any]]) -> str:
    if not previous:
        return ""
    rows = []
    for season in previous[:3]:
        status = _STATUS.get(str(season.get("status")), _STATUS["insufficient"])
        rows.append(
            f'<tr><th scope="row">{escape(season.get("years") or "—")}</th>'
            f'<td>{_observations(season)[0]}</td>'
            f'<td>{_time(season.get("start"), "Неизвестно")}</td>'
            f'<td>{_time(season.get("end"), "Неизвестно")}</td>'
            f'<td>{_duration(season)}</td><td class="heating-table-text">{status}</td></tr>'
        )
    return f"""<section class="heating-card"><h2>Предыдущие отопительные сезоны</h2>
<p class="heating-note">Продолжительность указана для сезонов с установленными началом и окончанием.</p>
<div class="heating-scroll" role="region" aria-label="Таблица предыдущих отопительных сезонов" tabindex="0">
<table class="heating-table"><thead><tr><th scope="col">Сезон</th><th scope="col">Период наблюдений</th>
<th scope="col">Начало</th><th scope="col">Окончание</th>
<th scope="col">Длительность</th><th scope="col">Состояние</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div></section>"""


def render_heating_season(data: dict[str, Any], timezone: str) -> str:
    """Render the published facts without recalculating the season's dates."""
    start = _local_date(data.get("start")) or _local_date(data.get("observed_start"))
    end = _local_date(data.get("end"))
    archive_end = end or _local_date(data.get("observed_end"))
    navigation = archive_navigation(
        "heating", start.isoformat() if start else "", archive_end.isoformat() if archive_end else "",
        "../latest.html",
    )
    status = data.get("status", "insufficient")
    title = "Отопительный сезон"
    if data.get("years"):
        title += " " + escape(data["years"])
    confirmed_end = _local_date(data.get("end_confirmed_at"))
    confirmation_start = end or (confirmed_end - timedelta(weeks=3) if confirmed_end else None)
    weeks = data.get("weeks", [])
    if weeks:
        week_detail = _chart(weeks, confirmation_start) + _weekly_table(weeks, confirmation_start)
    else:
        week_detail = '<p class="heating-note">В доступном периоде нет наблюдений за полные недели.</p>'
    previous = _season_history(data.get("previous", []))
    duration = _duration(data)
    observations, observed_days = _observations(data)
    duration_note = (
        f"<small>Наблюдения охватывают {observed_days} сут.</small>"
        if duration == "Не определена" and observed_days is not None else ""
    )
    note = (
        '<p class="heating-note">Недели, подтвердившие снижение активности, выделены на графике и в таблице.</p>'
        if confirmation_start else ""
    )
    if any(week.get("source") == "lower_bound" for week in weeks):
        note += (
            '<p class="heating-note">Для старых недель знак ≥ означает минимум. Архив сохранил время горения '
            'и часть интервалов отопления. Показываем большее из двух подтверждённых значений. '
            'Снижение подтверждаем, только если даже верхняя оценка не превышает 3%. '
            'В столбце горячей воды для этих недель учтено только время горения.</p>'
        )
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · ZontAnalyzer</title><style>{STYLE}{_HEATING_STYLE}</style></head>
<body><a class="skip-link" href="#report">К отчёту</a>
<header><div class="brand">ZontAnalyzer</div>{navigation}
<p class="timezone-note secondary">Местное время · {escape(timezone_label(timezone))}</p></header>
<main id="report" class="heating-report"><section class="hero">
<h1>{title}</h1>
<p class="heating-status">{_STATUS.get(status, _STATUS["insufficient"])}</p>
<p class="lead">{_season_intro(data, status)}</p>
<dl class="heating-boundaries">
{_boundary(data, 'start', 'Начало сезона', 'Не установлено')}
{_boundary(data, 'end', 'Окончание сезона', 'Не установлено')}
<div><dt>Длительность сезона</dt><dd>{duration}{duration_note}</dd></div>
<div><dt>Период наблюдений</dt><dd>{observations}</dd></div>
</dl></section>
<section class="heating-card"><h2>Отопление по неделям</h2>
{week_detail}{note}</section>
{previous}
<section class="heating-card heating-method"><h2>Как определяются границы</h2>
<p>Считаем, какую часть наблюдаемого времени котёл показывал «Отопление активно».
В этом режиме пламя может гаснуть. Нагрев воды и простой входят только в общее время.
Пропуски и неоднозначные сигналы исключаем. Неделя начинается в понедельник по местному времени.</p>
<ul>
<li>При покрытии менее 80% неделя прерывает серию наблюдений.</li>
<li>Начало подтверждают три недели подряд с долей от 10% и горением на отопление в каждой неделе.
Если известны моменты включений,
от первого до последнего должно пройти больше двух недель. Дату относим к первому понедельнику серии.</li>
<li>Если перед серией уже были две активные недели и перерыв на одну или две недели,
сезон отсчитываем с первого похолодания. Более долгий перерыв отделяет его от сезона.</li>
<li>Окончание сезона — первый понедельник в серии из трёх недель подряд с долей до 3% включительно.</li>
</ul></section></main>
<script>{_ARCHIVE_NAVIGATION_SCRIPT}</script></body></html>"""
