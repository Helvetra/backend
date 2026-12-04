"""
Renders the revenue report as one self-contained page with charts and tables.
The page loads nothing from the network, so it can be opened straight from disk.
"""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from html import escape

from scripts.revenue.charts import SERIES_SLOT, Column, column_chart, legend
from scripts.revenue.data import ReportData
from scripts.revenue.fx import HOME_CURRENCY, in_home
from scripts.revenue.model import ACTIVE, PAST_DUE, TRIALING, recurring_revenue
from scripts.revenue.page_style import SCRIPT, STYLE
from scripts.revenue.render import money


def _amount(value: Decimal) -> str:
    """Format an amount in the home currency."""
    return f"{HOME_CURRENCY} {value:,.2f}"


def _table(header: tuple[str, ...], rows: list[tuple[str, ...]], numeric: set[int]) -> str:
    """Build a table, right-aligning the numeric columns."""

    def cells(tag: str, row: tuple[str, ...]) -> str:
        return "".join(
            f"<{tag}{' class=num' if i in numeric else ''}>{escape(cell)}</{tag}>"
            for i, cell in enumerate(row)
        )

    body = "".join(f"<tr>{cells('td', row)}</tr>" for row in rows)
    return f"<table><thead><tr>{cells('th', header)}</tr></thead><tbody>{body}</tbody></table>"


def _tile(label: str, value: str, detail: str) -> str:
    """Build one headline figure with its label and a line of context."""
    return (
        f'<div class="tile"><div class="tile-label">{escape(label)}</div>'
        f'<div class="tile-value">{escape(value)}</div>'
        f'<div class="tile-detail">{escape(detail)}</div></div>'
    )


def _tiles(data: ReportData) -> str:
    """Build the headline row: recurring revenue, subscribers and churn."""
    mrr = in_home(recurring_revenue(data.current), data.rates)
    paying: dict[str, int] = defaultdict(int)
    for sub in data.current:
        if sub.status == ACTIVE:
            paying[sub.provider] += 1
    split = ", ".join(f"{count} {provider}" for provider, count in sorted(paying.items()))

    lost = at_start = 0
    if data.card_churn is not None:
        lost += len(data.card_churn.lost)
        at_start += data.card_churn.paying_at_start
    if data.app_store_churn is not None:
        lost += data.app_store_churn.lost
        at_start += data.app_store_churn.paying_at_start or 0
    rate = f"{lost / at_start * 100:.0f}% of {at_start} paying" if at_start else "no base yet"

    return (
        '<div class="tiles">'
        + "".join(
            (
                _tile("Monthly recurring revenue", _amount(mrr), "all providers combined"),
                _tile("Annual recurring revenue", _amount(mrr * 12), "monthly figure times 12"),
                _tile("Paying subscribers", str(sum(paying.values())), split or "none"),
                _tile(f"Lost, last {data.churn_days} days", str(lost), rate),
            )
        )
        + "</div>"
    )


def _chart_section(title: str, subtitle: str, columns: list[Column], providers: list[str]) -> str:
    """Build a chart with its legend and an equivalent table view."""
    header = ("Month", *providers, "Total")
    rows = [
        (
            column.label,
            *(f"{column.values.get(provider, Decimal(0)):,.2f}" for provider in providers),
            f"{column.total:,.2f}",
        )
        for column in columns
    ]
    return (
        f"<section><h2>{escape(title)}</h2><p class=sub>{escape(subtitle)}</p>"
        f"{legend(providers)}{column_chart(columns, providers, HOME_CURRENCY)}"
        f"<details><summary>Show as table</summary>"
        f"{_table(header, rows, set(range(1, len(header))))}</details></section>"
    )


def _history_section(data: ReportData, providers: list[str]) -> str:
    """Chart recurring revenue at each month end, split by provider."""
    columns = [Column(point.label, dict(point.monthly)) for point in data.history]
    return _chart_section(
        "Recurring revenue by month",
        f"{HOME_CURRENCY} per month at each month end, by provider",
        columns,
        providers,
    )


def _forecast_section(data: ReportData, providers: list[str]) -> str:
    """Chart the charges expected in each coming month, split by provider."""
    by_month: dict[str, dict[str, dict[str, Decimal]]] = {}
    for charge in data.charges:
        month = by_month.setdefault(charge.due_at.strftime("%Y-%m"), {})
        amounts = month.setdefault(charge.subscription.provider, defaultdict(Decimal))
        amounts[charge.currency] += charge.amount
    columns = [
        Column(month, {p: in_home(dict(a), data.rates) for p, a in by_provider.items()})
        for month, by_provider in by_month.items()
    ]
    return _chart_section(
        "Expected charges by month",
        f"{HOME_CURRENCY} charged to customers if every current subscriber renews",
        columns,
        providers,
    )


def _plans_section(data: ReportData) -> str:
    """List current recurring revenue per provider, plan and currency."""
    groups: dict[tuple[str, str, str, str], list[Decimal]] = defaultdict(list)
    for sub in data.current:
        if sub.status == ACTIVE:
            key = (sub.provider, sub.plan, sub.interval_label, sub.currency)
            groups[key].append(sub.monthly_amount)
    rows = [
        (provider, plan, interval, str(len(amounts)), money({currency: sum(amounts, Decimal(0))}))
        for (provider, plan, interval, currency), amounts in sorted(groups.items())
    ]
    extras = []
    for status, label in ((PAST_DUE, "Past due"), (TRIALING, "In trial")):
        count = sum(1 for sub in data.current if sub.status == status)
        if count:
            amounts = money(recurring_revenue(data.current, status))
            extras.append(f"<p class=sub>{label}, not counted: {count} ({escape(amounts)}).</p>")
    if data.internal:
        own = money(recurring_revenue(data.internal))
        extras.append(
            f"<p class=sub>Own accounts, not counted anywhere: {len(data.internal)} "
            f"({escape(own)} per month).</p>"
        )
    header = ("Source", "Plan", "Billing", "Subscribers", "Per month")
    return f"<section><h2>Plans</h2>{_table(header, rows, {3, 4})}{''.join(extras)}</section>"


def _upcoming_section(data: ReportData) -> str:
    """List the individual charges due in the coming days."""
    until = data.now + timedelta(days=data.list_days)
    rows = [
        (
            charge.due_at.strftime("%Y-%m-%d"),
            charge.subscription.provider,
            charge.subscription.plan,
            charge.subscription.interval_label,
            charge.subscription.reference,
            money({charge.currency: charge.amount}),
        )
        for charge in data.charges
        if charge.due_at < until
    ]
    header = ("Date", "Source", "Plan", "Billing", "Customer", "Amount")
    body = _table(header, rows, {5}) if rows else "<p class=sub>None.</p>"
    return f"<section><h2>Charges due in the next {data.list_days} days</h2>{body}</section>"


def render_page(data: ReportData) -> str:
    """Assemble the full page from the gathered figures."""
    providers = sorted(
        {provider for point in data.history for provider in point.monthly}
        | {charge.subscription.provider for charge in data.charges},
        key=lambda provider: (SERIES_SLOT.get(provider, 99), provider),
    )
    notes = "".join(f"<li>{escape(note)}</li>" for note in data.notes)
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width, initial-scale=1'>"
        f"<title>Helvetra revenue</title><style>{STYLE}</style></head>"
        '<body><main class="viz-root">'
        f"<header><h1>Helvetra revenue</h1><p class=sub>{data.now:%Y-%m-%d %H:%M} UTC</p></header>"
        f"{_tiles(data)}{_history_section(data, providers)}{_forecast_section(data, providers)}"
        f"{_plans_section(data)}{_upcoming_section(data)}"
        f"<section><h2>Notes</h2><ul class=notes>{notes}</ul></section>"
        f'</main><div id="tip" hidden></div><script>{SCRIPT}</script></body></html>'
    )
