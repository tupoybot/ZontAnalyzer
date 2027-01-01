"""Semantic chart tokens shared by every static report period."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChartRoleStyle:
    color: str
    dasharray: str | None = None
    marker: str | None = None


ROLE_STYLES = {
    "control_temperature": ChartRoleStyle("var(--chart-room, #1d6fa5)"),
    "target_temperature": ChartRoleStyle("var(--chart-target, #7d55c7)", "7 5"),
    "outdoor_temperature": ChartRoleStyle("var(--chart-outdoor, #2f8a67)"),
    "flow_temperature": ChartRoleStyle("var(--chart-flow, #cf5d32)"),
    "target_flow_temperature": ChartRoleStyle("var(--chart-flow-target, #b58217)", "7 5"),
    "return_temperature": ChartRoleStyle("var(--chart-return, #3f78a8)"),
    "dhw_temperature": ChartRoleStyle("var(--chart-water, #b13e7b)"),
    "burner_ch": ChartRoleStyle("var(--chart-heating, #b85c00)", marker="CH"),
    "burner_dhw": ChartRoleStyle("var(--chart-dhw, #0066b3)", marker="ГВС"),
    "heating_request": ChartRoleStyle("var(--chart-request, #4c6f92)", marker="CH"),
    "unknown": ChartRoleStyle("var(--chart-unknown, #697586)", "3 3", marker="?"),
    "missing": ChartRoleStyle("var(--chart-missing, #9aa5b1)", "2 3", marker="—"),
}

STATE_COLORS = {
    "ch": ROLE_STYLES["burner_ch"].color,
    "dhw": ROLE_STYLES["burner_dhw"].color,
    "burner": "var(--chart-burner, #e07a35)",
    "ch_flame": ROLE_STYLES["burner_ch"].color,
    "dhw_flame": ROLE_STYLES["burner_dhw"].color,
    "concurrent_unknown": ROLE_STYLES["unknown"].color,
    "unknown": ROLE_STYLES["unknown"].color,
    "missing": ROLE_STYLES["missing"].color,
}


def style_for(role: str) -> ChartRoleStyle:
    return ROLE_STYLES.get(role, ROLE_STYLES["unknown"])


def state_color(state: str) -> str:
    return STATE_COLORS.get(state.casefold(), STATE_COLORS["unknown"])
