"""Publish heating pages from the committed weekly index under the publisher lease."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .heating_season import VERSION, heating_document, heating_seasons

if TYPE_CHECKING:
    from zont_analyzer.cloud.publication import CloudPublication


def publish_heating_pages(
    entries: list[dict[str, Any]], items: dict[str, dict[str, Any]], *, timezone: str,
    output: Path, now: datetime, cloud: CloudPublication | None, fence: Callable[[], None],
    damaged: set[str],
) -> tuple[int, bool]:
    """Update changed projections only. The caller commits items and manifest together."""
    from zont_analyzer.reports.heating_season import render_heating_season

    from .incremental_publication import _micros, _stamp
    from .publication import _write_changed

    seasons = heating_seasons(entries, timezone)
    old = {item["href"] for item in entries if item["kind"] == "heating"}
    rendered = 0
    pending = False
    for data in reversed(seasons):
        href = f"heating/{data['observed_start']}.html"
        old.discard(href)
        digest = hashlib.sha256(json.dumps([VERSION, timezone, data], sort_keys=True).encode()).hexdigest()
        if href not in damaged and items.get(href, {}).get("digest") == digest:
            continue
        if rendered >= 8:
            pending = True
            continue
        fence()
        report = heating_document(data, timezone, now)
        html = render_heating_season(data, timezone)
        if cloud:
            entry, html_stamp, json_stamp = cloud.report(report, href, html, now, fence=fence)
        else:
            path = output / href
            _write_changed(path, html)
            _write_changed(path.with_suffix(".json"), report.model_dump_json(indent=2) + "\n")
            html_stamp, json_stamp = _stamp(path), _stamp(path.with_suffix(".json"))
            entry = {
                "kind": "heating", "start": data["observed_start"], "end": data["observed_end"],
                "href": href, "published_at": now.astimezone(UTC).isoformat(), "timezone": timezone,
                "complete": report.context["period"]["complete"], "nominal_end": report.period_end.isoformat(),
                "season": None,
            }
        entry["start_known"] = data["start"] is not None
        entry["heating_status"] = data["status"]
        entry["heating_years"] = data["years"]
        items[href] = {
            "href": href, "report_id": f"heating:{data['observed_start']}", "kind": "heating",
            "start": int(report.period_start.timestamp()), "end": int(report.period_end.timestamp()),
            "generated": _micros(now), "digest": digest, "lo": 0.0, "hi": 0.0, "comparisons": False,
            "dirty": 0, "queued": _micros(now), "entry": json.dumps(entry),
            "json_stamp": json_stamp, "html_stamp": html_stamp,
        }
        rendered += 1
    # A corrected weekly export can move or invalidate an inferred boundary.
    # Withdraw obsolete links, never remove archived files during publication.
    for href in old:
        items.pop(href, None)
    if rendered or old:
        entries[:] = [entry for entry in entries if entry["kind"] != "heating"]
        entries.extend(json.loads(item["entry"]) for item in items.values() if item["kind"] == "heating")
        entries.sort(key=lambda row: (row["kind"], row["start"]))
    return rendered, pending
