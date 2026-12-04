"""
Provider-neutral revenue model and the arithmetic behind the revenue report.
Turns a list of subscriptions into recurring revenue, churn and a schedule of expected charges.
"""

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

ACTIVE = "active"
TRIALING = "trialing"
PAST_DUE = "past_due"
CANCELLED = "cancelled"

_MONTHS_PER_UNIT = {
    "day": Decimal(12) / Decimal(365),
    "week": Decimal(12) / Decimal(52),
    "month": Decimal(1),
    "year": Decimal(12),
}


@dataclass(frozen=True)
class RecurringSubscription:
    """One customer's recurring plan, as reported by a payment provider."""

    provider: str
    reference: str
    plan: str
    currency: str
    period_amount: Decimal
    interval_unit: str
    interval_count: int
    status: str
    started_at: datetime
    next_charge_at: datetime | None = None
    cancels_at: datetime | None = None
    ended_at: datetime | None = None
    ever_paid: bool = True
    discounted: bool = False
    internal: bool = False

    @property
    def monthly_amount(self) -> Decimal:
        """Amount per billing period spread evenly over a month."""
        months = _MONTHS_PER_UNIT[self.interval_unit] * self.interval_count
        return self.period_amount / months

    @property
    def interval_label(self) -> str:
        """Human-readable billing interval, such as 'monthly' or 'every 3 months'."""
        if self.interval_count == 1:
            return {"day": "daily", "week": "weekly", "month": "monthly", "year": "yearly"}[
                self.interval_unit
            ]
        return f"every {self.interval_count} {self.interval_unit}s"


@dataclass(frozen=True)
class ChurnSummary:
    """Paying customers lost during a window, and how many are already set to leave."""

    paying_at_start: int
    lost: list[RecurringSubscription]
    lost_monthly: dict[str, Decimal]
    leaving: list[RecurringSubscription]
    trials_not_converted: int

    @property
    def rate(self) -> Decimal | None:
        """Share of customers paying at the window start that left, or None if there were none."""
        if self.paying_at_start == 0:
            return None
        return Decimal(len(self.lost)) / Decimal(self.paying_at_start)


@dataclass(frozen=True)
class ExpectedCharge:
    """A charge a provider is scheduled to collect from a customer."""

    due_at: datetime
    subscription: RecurringSubscription
    first_charge_after_trial: bool = False

    @property
    def amount(self) -> Decimal:
        """Amount the customer will be charged."""
        return self.subscription.period_amount

    @property
    def currency(self) -> str:
        """Currency of the charge."""
        return self.subscription.currency


def add_interval(moment: datetime, unit: str, count: int) -> datetime:
    """Move a date forward by one billing interval, clamping to the end of shorter months."""
    if unit == "day":
        return moment + timedelta(days=count)
    if unit == "week":
        return moment + timedelta(weeks=count)
    months = count * (12 if unit == "year" else 1)
    month_index = moment.month - 1 + months
    year = moment.year + month_index // 12
    month = month_index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def monthly_total(subscriptions: list[RecurringSubscription]) -> dict[str, Decimal]:
    """Sum the monthly amount of the given subscriptions per currency."""
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for sub in subscriptions:
        totals[sub.currency] += sub.monthly_amount
    return dict(totals)


def recurring_revenue(
    subscriptions: list[RecurringSubscription], status: str = ACTIVE
) -> dict[str, Decimal]:
    """Sum monthly recurring revenue per currency for subscriptions in the given state."""
    return monthly_total([sub for sub in subscriptions if sub.status == status])


def paying_at(
    subscriptions: list[RecurringSubscription], moment: datetime
) -> list[RecurringSubscription]:
    """Return the subscriptions that were in a paid period at a past moment.

    Uses each subscription's current price, so earlier plan or price changes are not reflected.
    """
    return [
        sub
        for sub in subscriptions
        if sub.ever_paid
        and sub.started_at <= moment
        and (sub.ended_at is None or sub.ended_at > moment)
    ]


def churn(
    subscriptions: list[RecurringSubscription], window_start: datetime, window_end: datetime
) -> ChurnSummary:
    """Measure customers lost between two dates against those paying when the window opened."""
    paying_at_start = 0
    lost: list[RecurringSubscription] = []
    lost_monthly: dict[str, Decimal] = defaultdict(Decimal)
    trials_not_converted = 0

    for sub in subscriptions:
        ended_in_window = sub.ended_at is not None and window_start <= sub.ended_at < window_end
        if not sub.ever_paid:
            trials_not_converted += int(ended_in_window)
            continue
        if sub.started_at < window_start and (sub.ended_at is None or sub.ended_at >= window_start):
            paying_at_start += 1
        if ended_in_window:
            lost.append(sub)
            lost_monthly[sub.currency] += sub.monthly_amount

    leaving = [
        sub
        for sub in subscriptions
        if sub.status == ACTIVE and sub.cancels_at is not None and sub.ended_at is None
    ]
    return ChurnSummary(
        paying_at_start=paying_at_start,
        lost=sorted(lost, key=lambda sub: sub.ended_at or window_start),
        lost_monthly=dict(lost_monthly),
        leaving=sorted(leaving, key=lambda sub: sub.cancels_at or window_end),
        trials_not_converted=trials_not_converted,
    )


def expected_charges(
    subscriptions: list[RecurringSubscription], now: datetime, until: datetime
) -> list[ExpectedCharge]:
    """List every charge due before a cutoff, repeating each subscription at its own interval."""
    charges: list[ExpectedCharge] = []
    for sub in subscriptions:
        if sub.status not in (ACTIVE, TRIALING) or sub.next_charge_at is None:
            continue
        due_at = sub.next_charge_at
        first = sub.status == TRIALING
        repeat = 0
        while due_at < until:
            if sub.cancels_at is not None and due_at >= sub.cancels_at:
                break
            if due_at >= now:
                charges.append(ExpectedCharge(due_at, sub, first_charge_after_trial=first))
            first = False
            # Step from the first date each time, so a charge on the 31st that falls on
            # the 28th in February returns to the 31st afterwards.
            repeat += 1
            due_at = add_interval(
                sub.next_charge_at, sub.interval_unit, sub.interval_count * repeat
            )
    return sorted(charges, key=lambda charge: charge.due_at)


def charges_by_month(charges: list[ExpectedCharge]) -> dict[str, dict[str, Decimal]]:
    """Total expected charges per calendar month and currency, in chronological order."""
    totals: dict[str, dict[str, Decimal]] = {}
    for charge in charges:
        month = totals.setdefault(charge.due_at.strftime("%Y-%m"), defaultdict(Decimal))
        month[charge.currency] += charge.amount
    return {month: dict(amounts) for month, amounts in totals.items()}
