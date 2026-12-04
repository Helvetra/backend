"""
Plain-text rendering of the revenue report sections.
Keeps formatting apart from the arithmetic so the numbers stay testable on their own.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from scripts.revenue.apple_reports import AppStoreChurn
from scripts.revenue.data import ReportData
from scripts.revenue.fx import HOME_CURRENCY, Rates
from scripts.revenue.history import HistoryPoint
from scripts.revenue.model import (
    ACTIVE,
    PAST_DUE,
    TRIALING,
    ChurnSummary,
    ExpectedCharge,
    RecurringSubscription,
    charges_by_month,
    recurring_revenue,
)


def money(amounts: dict[str, Decimal]) -> str:
    """Format per-currency totals, such as 'CHF 123.50 + EUR 8.00'."""
    if not amounts:
        return "0.00"
    return " + ".join(f"{currency} {amount:,.2f}" for currency, amount in sorted(amounts.items()))


def _table(rows: list[tuple[str, ...]], right_aligned: set[int]) -> list[str]:
    """Lay out rows in padded columns, right-aligning the numeric ones."""
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = []
    for row in rows:
        cells = [
            cell.rjust(widths[i]) if i in right_aligned else cell.ljust(widths[i])
            for i, cell in enumerate(row)
        ]
        lines.append("  " + "  ".join(cells).rstrip())
    return lines


def render_recurring(
    subscriptions: list[RecurringSubscription],
    rates: Rates | None = None,
    internal: list[RecurringSubscription] | None = None,
) -> list[str]:
    """Show recurring revenue per plan, then monthly and annual totals."""
    groups: dict[tuple[str, str, str, str], list[RecurringSubscription]] = defaultdict(list)
    for sub in subscriptions:
        if sub.status == ACTIVE:
            groups[(sub.provider, sub.plan, sub.interval_label, sub.currency)].append(sub)

    lines = ["RECURRING REVENUE", ""]
    if groups:
        rows = [("Source", "Plan", "Billing", "Subscribers", "MRR")]
        for (provider, plan, interval, currency), members in sorted(groups.items()):
            monthly = sum((sub.monthly_amount for sub in members), Decimal(0))
            rows.append((provider, plan, interval, str(len(members)), money({currency: monthly})))
        lines += _table(rows, right_aligned={3, 4}) + [""]

    mrr = recurring_revenue(subscriptions)
    arr = {currency: amount * 12 for currency, amount in mrr.items()}
    lines.append(f"  MRR  {money(mrr)}")
    lines.append(f"  ARR  {money(arr)}")
    if rates is not None and rates.needed_for(mrr):
        lines.append("")
        lines.append(f"  MRR in {HOME_CURRENCY}  {rates.describe(mrr)}")
        lines.append(f"  ARR in {HOME_CURRENCY}  {rates.describe(arr)}")
        lines.append(f"  Converted at reference rates of {rates.as_of}.")

    past_due = recurring_revenue(subscriptions, PAST_DUE)
    if past_due:
        lines.append(f"  Past due, not counted above: {money(past_due)} per month")
    trials = [sub for sub in subscriptions if sub.status == TRIALING]
    if trials:
        potential = recurring_revenue(subscriptions, TRIALING)
        lines.append(f"  In trial, not counted above: {len(trials)} ({money(potential)} per month)")
    if internal:
        own = money(recurring_revenue(internal))
        lines.append(f"  Own accounts, not counted anywhere: {len(internal)} ({own} per month)")
    if any(sub.discounted for sub in subscriptions if sub.status == ACTIVE):
        lines.append("  Note: at least one subscription has a discount. Amounts are list prices.")
    return lines


def render_churn(summary: ChurnSummary, days: int) -> list[str]:
    """Show customers lost in the window, the resulting rate, and scheduled cancellations."""
    lines = [f"CHURN, CARD SUBSCRIPTIONS, LAST {days} DAYS", ""]
    lines.append(f"  Paying at window start: {summary.paying_at_start}")
    lines.append(f"  Lost: {len(summary.lost)} ({money(summary.lost_monthly)} per month)")
    if summary.rate is not None:
        lines.append(f"  Customer churn rate: {summary.rate * 100:.1f}%")
    for sub in summary.lost:
        ended = sub.ended_at.strftime("%Y-%m-%d") if sub.ended_at else "?"
        lines.append(f"    {ended}  {sub.provider}  {sub.plan}  {sub.reference}")
    if summary.trials_not_converted:
        lines.append(f"  Trials ended without paying: {summary.trials_not_converted}")
    if summary.leaving:
        lines.append(f"  Cancelled, still in paid period: {len(summary.leaving)}")
        for sub in summary.leaving:
            ends = sub.cancels_at.strftime("%Y-%m-%d") if sub.cancels_at else "?"
            lines.append(f"    ends {ends}  {sub.provider}  {sub.plan}  {sub.reference}")
    return lines


def render_app_store_churn(summary: AppStoreChurn, days: int, as_of: date | None) -> list[str]:
    """Show in-app subscribers lost in the window, per plan, with the rate when known."""
    lines = [f"CHURN, IN-APP SUBSCRIPTIONS, LAST {days} DAYS", ""]
    if as_of is None:
        return lines + ["  No recent subscription report available from the store."]
    lines.append(f"  Latest store report: {as_of.isoformat()}")
    if summary.paying_at_start is not None:
        lines.append(f"  Paying at window start: {summary.paying_at_start}")
    lines.append(f"  Lost: {summary.lost}")
    if summary.rate is not None:
        lines.append(f"  Customer churn rate: {summary.rate * 100:.1f}%")
    for plan, count in sorted(summary.lost_by_plan.items()):
        lines.append(f"    {count}  {plan}")
    if summary.trials_not_converted:
        lines.append(f"  Trials ended without paying: {summary.trials_not_converted}")
    return lines


def render_expected(
    charges: list[ExpectedCharge],
    itemise_until: datetime,
    itemise_days: int,
    rates: Rates | None = None,
) -> list[str]:
    """List individual upcoming charges, then the total expected per calendar month."""
    lines = [f"EXPECTED CHARGES, NEXT {itemise_days} DAYS", ""]
    upcoming = [charge for charge in charges if charge.due_at < itemise_until]
    if upcoming:
        rows = [("Date", "Source", "Plan", "Billing", "Customer", "Amount")]
        for charge in upcoming:
            sub = charge.subscription
            note = " (first after trial)" if charge.first_charge_after_trial else ""
            rows.append(
                (
                    charge.due_at.strftime("%Y-%m-%d"),
                    sub.provider,
                    sub.plan,
                    sub.interval_label,
                    sub.reference,
                    money({charge.currency: charge.amount}) + note,
                )
            )
        lines += _table(rows, right_aligned=set())
    else:
        lines.append("  None")

    lines += ["", "EXPECTED CHARGES PER MONTH", ""]
    by_month = charges_by_month(charges)
    if by_month:
        convert = rates is not None and any(rates.needed_for(a) for a in by_month.values())
        rows = [("Month", "Charges", "Total") + ((f"In {HOME_CURRENCY}",) if convert else ())]
        counts: dict[str, int] = defaultdict(int)
        for charge in charges:
            counts[charge.due_at.strftime("%Y-%m")] += 1
        for month, amounts in by_month.items():
            row = (month, str(counts[month]), money(amounts))
            if convert and rates is not None:
                row += (rates.describe(amounts) if rates.needed_for(amounts) else "",)
            rows.append(row)
        lines += _table(rows, right_aligned={1, 2, 3})
    else:
        lines.append("  None")
    lines.append("")
    lines.append("  Assumes every current subscriber renews. Usage-based overage is not forecast.")
    return lines


def render_history(points: list[HistoryPoint]) -> list[str]:
    """Show recurring revenue and paying subscribers at each month end, per provider."""
    lines = [f"RECURRING REVENUE HISTORY, IN {HOME_CURRENCY}", ""]
    providers = sorted({provider for point in points for provider in point.monthly})
    rows = [("Month", *providers, "Total", "Subscribers")]
    for point in points:
        rows.append(
            (
                point.label,
                *(f"{point.monthly.get(provider, Decimal(0)):,.2f}" for provider in providers),
                f"{point.total:,.2f}",
                str(sum(point.subscribers.values())),
            )
        )
    return lines + _table(rows, right_aligned=set(range(1, len(rows[0]))))


def render_text(data: ReportData) -> str:
    """Assemble the full terminal report from the gathered figures."""
    sections = [
        render_recurring(data.current, data.rates, data.internal),
        render_history(data.history),
    ]
    if data.card_churn is not None:
        sections.append(render_churn(data.card_churn, data.churn_days))
    if data.app_store_churn is not None:
        sections.append(
            render_app_store_churn(data.app_store_churn, data.churn_days, data.app_store_as_of)
        )
    sections.append(
        render_expected(
            data.charges, data.now + timedelta(days=data.list_days), data.list_days, data.rates
        )
    )
    sections.append(["NOTES", ""] + [f"  {note}" for note in data.notes])
    body = "\n\n".join("\n".join(section) for section in sections)
    return f"Helvetra revenue report, {data.now:%Y-%m-%d %H:%M} UTC\n\n{body}"
