"""
Interprets in-app subscription reports: recurring revenue, churn and estimated renewals.
Works on plain report rows, so it can be tested without any network access.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from scripts.revenue.apple_source import Row
from scripts.revenue.model import (
    ACTIVE,
    PAST_DUE,
    TRIALING,
    RecurringSubscription,
    add_interval,
)

PROVIDER = "apple"

_PAID_COLUMNS = (
    "Active Standard Price Subscriptions",
    "Active Pay Up Front Introductory Offer Subscriptions",
    "Active Pay as You Go Introductory Offer Subscriptions",
    "Pay Up Front Promotional Offer Subscriptions",
    "Pay As You Go Promotional Offer Subscriptions",
    "Pay Up Front Offer Code Subscriptions",
    "Pay As You Go Offer Code Subscriptions",
    "Pay Up Front Win-Back Offers",
    "Pay As You Go Win-Back Offers",
)
_TRIAL_COLUMNS = (
    "Active Free Trial Introductory Offer Subscriptions",
    "Free Trial Promotional Offer Subscriptions",
    "Free Trial Offer Code Subscriptions",
    "Free Trial Win-Back Offers",
)
_UNPAID_COLUMNS = ("Billing Retry", "Grace Period")

# Reports lag by a day or two, so a renewal this recent may simply not be published yet.
_REPORT_LAG_DAYS = 3
_UNKNOWN_START = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class AppStoreChurn:
    """In-app subscribers lost during a window, counted per plan."""

    paying_at_start: int | None
    lost_by_plan: dict[str, int]
    trials_not_converted: int

    @property
    def lost(self) -> int:
        """Total paying subscribers lost."""
        return sum(self.lost_by_plan.values())

    @property
    def rate(self) -> Decimal | None:
        """Share of subscribers paying at the window start that left, when that is known."""
        if not self.paying_at_start:
            return None
        return Decimal(self.lost) / Decimal(self.paying_at_start)


def _get(row: Row, column: str) -> str:
    """Read a column regardless of header capitalisation."""
    wanted = column.lower()
    for key, value in row.items():
        if key.lower() == wanted:
            return value
    return ""


def _number(row: Row, column: str) -> Decimal:
    """Read a numeric column, treating blanks and unreadable values as zero."""
    try:
        return Decimal(_get(row, column) or "0")
    except InvalidOperation:
        return Decimal(0)


def _count(row: Row, columns: tuple[str, ...]) -> int:
    """Add up several subscriber-count columns of one row."""
    return sum(int(_number(row, column)) for column in columns)


def _interval(row: Row) -> tuple[str, int]:
    """Read the billing interval from a duration such as '1 Month' or '7 Days'."""
    parts = _get(row, "Standard Subscription Duration").split()
    if len(parts) != 2 or not parts[0].isdigit():
        return "month", 1
    return parts[1].lower().rstrip("s"), int(parts[0])


def _day(text: str) -> date | None:
    """Parse a report date in either of the formats the store is known to use."""
    for pattern in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def _subscription(row: Row, status: str, **extra: object) -> RecurringSubscription:
    """Build a model subscription from the plan, proceeds and interval columns of a row."""
    unit, count = _interval(row)
    fields: dict[str, object] = dict(
        provider=PROVIDER,
        reference="",
        plan=_get(row, "Subscription Name"),
        currency=_get(row, "Proceeds Currency").upper(),
        period_amount=_number(row, "Developer Proceeds"),
        interval_unit=unit,
        interval_count=count,
        status=status,
        started_at=_UNKNOWN_START,
    )
    fields.update(extra)
    return RecurringSubscription(**fields)  # type: ignore[arg-type]


def paying_count(summary_rows: list[Row]) -> int:
    """Count subscribers currently in a paid period."""
    return sum(_count(row, _PAID_COLUMNS) for row in summary_rows)


def subscriptions_from_summary(summary_rows: list[Row]) -> list[RecurringSubscription]:
    """Expand the store's per-plan subscriber counts into one model subscription each.

    The store reports counts, not individual subscribers, so these carry no customer
    reference and no renewal date. Amounts are proceeds after the store's commission.
    """
    subscriptions = []
    for row in summary_rows:
        for status, columns in (
            (ACTIVE, _PAID_COLUMNS),
            (TRIALING, _TRIAL_COLUMNS),
            (PAST_DUE, _UNPAID_COLUMNS),
        ):
            subscriptions += [_subscription(row, status)] * _count(row, columns)
    return subscriptions


def churn_from_events(event_rows: list[Row], paying_at_start: int | None) -> AppStoreChurn:
    """Count subscribers whose paid access ended or was refunded during the window."""
    lost_by_plan: dict[str, int] = defaultdict(int)
    trials_not_converted = 0
    for row in event_rows:
        event = _get(row, "Event").lower()
        if not event.startswith(("cancel", "refund")):
            continue
        quantity = int(_number(row, "Quantity")) or 1
        # A subscriber who left without a single paid period was only ever on a trial.
        paid_periods = _get(row, "Consecutive Paid Periods")
        if paid_periods.isdigit() and int(paid_periods) == 0:
            trials_not_converted += quantity
        else:
            lost_by_plan[_get(row, "Subscription Name")] += quantity
    return AppStoreChurn(paying_at_start, dict(lost_by_plan), trials_not_converted)


def renewals_from_transactions(
    transaction_rows: list[Row], today: date
) -> list[RecurringSubscription]:
    """Estimate each subscriber's next renewal from their most recent payment.

    The store publishes no renewal dates, so this assumes a renewal one billing interval
    after the last payment. It cannot see subscribers who have switched off auto-renewal.
    """
    latest: dict[tuple[str, str], tuple[date, Row]] = {}
    for row in transaction_rows:
        subscriber = _get(row, "Subscriber ID")
        paid_on = _day(_get(row, "Event Date"))
        if not subscriber or paid_on is None:
            continue
        key = (subscriber, _get(row, "Subscription Group ID"))
        if key not in latest or paid_on >= latest[key][0]:
            latest[key] = (paid_on, row)

    subscriptions = []
    for (subscriber, _group), (paid_on, row) in sorted(latest.items()):
        refunded = _get(row, "Refund").lower() == "yes" or _number(row, "Customer Price") < 0
        if refunded or _number(row, "Developer Proceeds") <= 0:
            continue
        unit, count = _interval(row)
        next_charge = add_interval(
            datetime(paid_on.year, paid_on.month, paid_on.day, tzinfo=timezone.utc), unit, count
        )
        if (today - next_charge.date()).days > _REPORT_LAG_DAYS:
            continue  # Renewal date passed without a new payment: the subscription lapsed.
        if next_charge.date() < today:
            next_charge = add_interval(next_charge, unit, count)
        subscriptions.append(
            _subscription(
                row,
                ACTIVE,
                reference=f"subscriber {subscriber[-6:]}",
                next_charge_at=next_charge,
            )
        )
    return subscriptions
