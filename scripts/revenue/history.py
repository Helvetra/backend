"""
Builds the month-by-month history of recurring revenue per provider.
Each point is the recurring revenue and paying subscriber count at one month end.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from scripts.revenue.fx import Rates, in_home
from scripts.revenue.model import RecurringSubscription, monthly_total


@dataclass(frozen=True)
class HistoryPoint:
    """Recurring revenue in the home currency and paying subscribers, per provider."""

    label: str
    monthly: dict[str, Decimal]
    subscribers: dict[str, int]

    @property
    def total(self) -> Decimal:
        """Recurring revenue across all providers."""
        return sum(self.monthly.values(), Decimal(0))


def month_ends(today: date, months: int) -> list[date]:
    """Return the last day of each of the previous months, oldest first."""
    ends = []
    first_of_month = today.replace(day=1)
    for _ in range(months):
        last_day = first_of_month - timedelta(days=1)
        ends.append(last_day)
        first_of_month = last_day.replace(day=1)
    return list(reversed(ends))


def history_point(
    label: str, paying: dict[str, list[RecurringSubscription]], rates: Rates | None
) -> HistoryPoint:
    """Summarise the subscriptions paying at one moment, grouped by provider."""
    return HistoryPoint(
        label=label,
        monthly={
            provider: in_home(monthly_total(subs), rates) for provider, subs in paying.items()
        },
        subscribers={provider: len(subs) for provider, subs in paying.items()},
    )
