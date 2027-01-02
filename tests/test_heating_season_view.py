from datetime import date, timedelta
from html.parser import HTMLParser
from typing import Any

from zont_analyzer.reports.heating_season import render_heating_season


def sample_season() -> dict[str, Any]:
    start = date(2026, 10, 5)
    weeks = []
    for index in range(33):
        day = start + timedelta(weeks=index)
        state, share = ("low", 1.5) if index >= 30 else ("high", 38.25)
        if index == 13:
            state, share = "missing", None
        weeks.append(
            {
                "start": day.isoformat(),
                "state": state,
                "heating_hours": 160 * share / 100 if share is not None else None,
                "dhw_hours": 9 if share is not None else None,
                "known_hours": 160 if share is not None else None,
                "unknown_hours": 8 if share is not None else 168,
                "coverage_pct": 95.24 if share is not None else 0,
                "heating_pct": share,
            }
        )
    return {
        "years": "2026/2027",
        "start": start.isoformat(),
        "end": weeks[30]["start"],
        "start_confirmed_at": (start + timedelta(weeks=3)).isoformat(),
        "end_confirmed_at": (start + timedelta(weeks=33)).isoformat(),
        "observed_start": start.isoformat(),
        "observed_end": weeks[30]["start"],
        "duration_days": 210,
        "status": "ended",
        "weeks": weeks,
        "previous": [
            {
                "years": f"{year}/{year + 1}",
                "start": date(year, 10, 1).isoformat(),
                "end": date(year + 1, 5, 1).isoformat(),
                "observed_start": date(year, 10, 1).isoformat(),
                "observed_end": date(year + 1, 5, 1).isoformat(),
                "duration_days": 212,
                "status": "ended",
            }
            for year in range(2025, 2021, -1)
        ],
    }


class Tags(HTMLParser):
    def __init__(self, source: str):
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.feed(source)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def test_heating_season_displays_measured_duration_and_post_season_confirmation() -> None:
    data = sample_season()
    html = render_heating_season(data, "Etc/GMT-4")
    tags = Tags(html).tags

    assert html.startswith("<!doctype html>")
    assert "<title>Отопительный сезон 2026/2027 · ZontAnalyzer</title>" in html
    assert "<h1>Отопительный сезон 2026/2027</h1>" in html
    assert '<th scope="row">2025/2026</th>' in html
    assert ('html', {'lang': 'ru'}) in tags
    nav = next(attrs for tag, attrs in tags if tag == "nav")
    assert nav["data-report-kind"] == "heating"
    assert nav["data-report-start"] == data["start"]
    assert nav["data-report-end"] == data["end"]
    assert ("a", {"href": "../latest.html"}) in tags
    assert "Самара, Удмуртия" in html
    assert "prefers-color-scheme:dark" in html
    assert "210 сут." in html
    assert "Подтверждено" in html
    assert data["end_confirmed_at"] in html
    assert "38,25%" in html
    assert "доля недоступна" in html
    assert any(attrs.get("class") == "heating-missing" for tag, attrs in tags if tag == "text")
    assert sum(attrs.get("class") == "heating-confirmation" for tag, attrs in tags if tag == "tr") == 3
    assert ('details', {}) in tags
    assert "Часы и покрытие по неделям" in html
    assert "Горячая вода, ч" in html
    assert "Неизвестное состояние, ч" in html
    assert "2023-10-01" in html
    assert "2022-10-01" not in html


def test_heating_season_unknown_beginning_shows_observations_without_duration() -> None:
    data = sample_season()
    data.update(start=None, duration_days=None, status="ongoing", end=None, end_confirmed_at=None)
    data["previous"][0].update(start=None, duration_days=None)
    tags_html = render_heating_season(data, "UTC")
    assert 'data-report-start="2026-10-05"' in tags_html
    assert "Устойчивая работа отопления подтверждена" in tags_html
    assert "Предшествующих данных недостаточно" in tags_html
    assert "Наблюдения охватывают 210 сут." in tags_html
    assert "Не определена" in tags_html
    assert '<dt>Начало сезона</dt><dd>Не установлено<small>Обогрев виден с' in tags_html
    assert '<time datetime="2027-05-02">02.05.2027</time>' in tags_html


def test_heating_season_low_activity_does_not_confirm_unknown_end() -> None:
    data = sample_season()
    data.update(end=None, duration_days=None, status="uncertain")
    html = render_heating_season(data, "UTC")
    assert "дата окончания неизвестна" in html
    assert '<dt>Окончание сезона</dt><dd>Не установлено<small>Снижение активности подтверждено' in html
    assert sum(attrs.get("class") == "heating-confirmation" for tag, attrs in Tags(html).tags if tag == "tr") == 3


def test_heating_season_without_full_weeks_explains_status() -> None:
    html = render_heating_season({"status": "insufficient"}, 'UTC <"test">')
    assert "Недостаточно данных" in html
    assert "от 10% и достаточным покрытием" in html
    assert "нет наблюдений за полные недели" in html
    assert 'UTC &lt;&quot;test&quot;&gt;' in html
    assert "<svg" not in html
    assert "Предыдущие отопительные сезоны" not in html
