"""
Draws stacked column charts as inline vector graphics for the revenue page.
One colour per provider, kept the same in every chart and in the legend.
"""

from dataclasses import dataclass
from decimal import Decimal
from html import escape

# A provider keeps its colour slot everywhere, whichever providers a chart happens to show.
SERIES_SLOT = {"stripe": 1, "apple": 2}

_WIDTH = 720
_HEIGHT = 240
_LEFT = 52
_RIGHT = 12
_TOP = 22
_BOTTOM = 28
_BAR_WIDTH = 24
_GAP = 2
_RADIUS = 4


@dataclass(frozen=True)
class Column:
    """One stacked column: a label and an amount per provider."""

    label: str
    values: dict[str, Decimal]

    @property
    def total(self) -> Decimal:
        """Sum of the column's amounts."""
        return sum(self.values.values(), Decimal(0))


def _axis_step(maximum: float) -> float:
    """Pick a round tick spacing that gives at most four ticks above zero."""
    step = 1.0
    while True:
        for multiple in (1, 2, 5):
            if maximum / (step * multiple) <= 4:
                return step * multiple
        step *= 10


def _segment(x: float, top: float, bottom: float, rounded: bool) -> str:
    """Outline one column segment, rounding its top corners when it is the column's cap."""
    right = x + _BAR_WIDTH
    radius = min(_RADIUS, (bottom - top) / 2) if rounded else 0
    return (
        f"M{x:.1f},{bottom:.1f} V{top + radius:.1f} Q{x:.1f},{top:.1f} {x + radius:.1f},{top:.1f} "
        f"H{right - radius:.1f} Q{right:.1f},{top:.1f} {right:.1f},{top + radius:.1f} "
        f"V{bottom:.1f} Z"
    )


def legend(providers: list[str]) -> str:
    """Build the colour key naming each provider."""
    items = "".join(
        f'<span class="key"><i class="swatch s{SERIES_SLOT.get(p, 1)}"></i>{escape(p)}</span>'
        for p in providers
    )
    return f'<div class="legend">{items}</div>'


def column_chart(columns: list[Column], providers: list[str], unit: str) -> str:
    """Draw stacked columns with a value axis, selective total labels and hover details."""
    if not columns:
        return "<p class=sub>Nothing to show.</p>"
    maximum = max(float(column.total) for column in columns) or 1.0
    step = _axis_step(maximum)
    top_value = step * -(-maximum // step)
    plot_height = _HEIGHT - _TOP - _BOTTOM
    band = (_WIDTH - _LEFT - _RIGHT) / len(columns)
    baseline = _HEIGHT - _BOTTOM

    def y(value: float) -> float:
        return baseline - value / top_value * plot_height

    parts = [f'<svg viewBox="0 0 {_WIDTH} {_HEIGHT}" role="img" class="chart">']
    tick = 0.0
    while tick <= top_value + 1e-9:
        parts.append(
            f'<line class="grid" x1="{_LEFT}" x2="{_WIDTH - _RIGHT}" y1="{y(tick):.1f}" '
            f'y2="{y(tick):.1f}"/><text class="axis" x="{_LEFT - 8}" y="{y(tick) + 4:.1f}" '
            f'text-anchor="end">{tick:,.0f}</text>'
        )
        tick += step

    highest = max(range(len(columns)), key=lambda i: columns[i].total)
    labelled = {highest, len(columns) - 1}
    for index, column in enumerate(columns):
        x = _LEFT + band * index + (band - _BAR_WIDTH) / 2
        shown = [p for p in providers if column.values.get(p, Decimal(0)) > 0]
        running = 0.0
        for provider in shown:
            value = float(column.values[provider])
            bottom = y(running) - (_GAP if running else 0)
            top = y(running + value)
            running += value
            if bottom - top < 0.5:
                continue
            path = _segment(x, top, bottom, rounded=provider == shown[-1])
            parts.append(f'<path class="s{SERIES_SLOT.get(provider, 1)}" d="{path}"/>')
        centre = x + _BAR_WIDTH / 2
        parts.append(
            f'<text class="axis" x="{centre:.1f}" y="{_HEIGHT - 8}" text-anchor="middle">'
            f"{escape(column.label)}</text>"
        )
        if index in labelled and column.total > 0:
            parts.append(
                f'<text class="value" x="{centre:.1f}" y="{y(running) - 6:.1f}" '
                f'text-anchor="middle">{column.total:,.2f}</text>'
            )
        lines = [f"{column.label}: {unit} {column.total:,.2f}"] + [
            f"{p}: {column.values[p]:,.2f}" for p in shown
        ]
        parts.append(
            f'<rect class="hit" x="{_LEFT + band * index:.1f}" y="{_TOP}" width="{band:.1f}" '
            f'height="{plot_height}" data-tip="{escape("|".join(lines), quote=True)}"/>'
        )
    parts.append("</svg>")
    return "".join(parts)
