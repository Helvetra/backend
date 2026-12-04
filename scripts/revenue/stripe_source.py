"""
Reads card-billed subscriptions from the payment provider and maps them to the revenue model.
Read-only: it lists subscriptions and never creates or changes anything.
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import stripe

from scripts.revenue.model import (
    ACTIVE,
    CANCELLED,
    PAST_DUE,
    TRIALING,
    RecurringSubscription,
)

PROVIDER = "stripe"

# Subscriptions that never completed a first payment, or are paused, carry no revenue.
_STATUS_MAP = {
    "active": ACTIVE,
    "trialing": TRIALING,
    "past_due": PAST_DUE,
    "unpaid": PAST_DUE,
    "canceled": CANCELLED,
}


def _moment(timestamp: int | None) -> datetime | None:
    """Convert a Unix timestamp to an aware datetime, keeping missing values missing."""
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc)


def _fixed_price_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the line items billed at a fixed recurring price, leaving out usage-based ones."""
    items = (data.get("items") or {}).get("data") or []
    return [
        item
        for item in items
        if ((item.get("price") or {}).get("recurring") or {}).get("usage_type") != "metered"
    ]


def _customer_label(data: dict[str, Any], show_emails: bool) -> str:
    """Identify the customer by email when requested and available, otherwise by customer ID."""
    customer = data.get("customer")
    if isinstance(customer, dict):
        if show_emails and customer.get("email"):
            return str(customer["email"])
        return str(customer.get("id", "unknown"))
    return str(customer or "unknown")


def _paying_since(
    data: dict[str, Any], trial_end: datetime | None, ended_during_trial: bool
) -> datetime:
    """Return when the customer started paying: after the trial if there was one."""
    started = _moment(data.get("start_date") or data.get("created")) or datetime.now(
        tz=timezone.utc
    )
    if trial_end is not None and trial_end > started and not ended_during_trial:
        return trial_end
    return started


def _customer_id(data: dict[str, Any]) -> str:
    """Return the customer's identifier whether or not the customer record is included."""
    customer = data.get("customer")
    if isinstance(customer, dict):
        return str(customer.get("id", ""))
    return str(customer or "")


def subscription_from_stripe(
    data: dict[str, Any],
    show_emails: bool = False,
    internal_customers: frozenset[str] = frozenset(),
) -> RecurringSubscription | None:
    """Map one provider subscription to the revenue model, or None if it carries no revenue."""
    status = _STATUS_MAP.get(data.get("status", ""))
    items = _fixed_price_items(data)
    if status is None or not items:
        return None

    first_price = items[0]["price"]
    recurring = first_price["recurring"]
    period_cents = sum(
        (item["price"].get("unit_amount") or 0) * (item.get("quantity") or 1) for item in items
    )

    trial_end = _moment(data.get("trial_end"))
    ended_at = _moment(data.get("ended_at"))
    period_end = _moment(items[0].get("current_period_end") or data.get("current_period_end"))

    cancels_at = _moment(data.get("cancel_at"))
    if cancels_at is None and data.get("cancel_at_period_end"):
        cancels_at = period_end

    ended_during_trial = (
        status == CANCELLED
        and trial_end is not None
        and ended_at is not None
        and ended_at <= trial_end
    )

    return RecurringSubscription(
        provider=PROVIDER,
        reference=_customer_label(data, show_emails),
        plan=first_price.get("lookup_key") or first_price.get("nickname") or first_price["id"],
        currency=str(first_price.get("currency", "")).upper(),
        period_amount=Decimal(period_cents) / Decimal(100),
        interval_unit=recurring["interval"],
        interval_count=recurring.get("interval_count") or 1,
        status=status,
        started_at=_paying_since(data, trial_end, ended_during_trial),
        next_charge_at=trial_end if status == TRIALING else period_end,
        cancels_at=cancels_at,
        ended_at=ended_at,
        ever_paid=status != TRIALING and not ended_during_trial,
        discounted=bool(data.get("discounts") or data.get("discount")),
        internal=_customer_id(data) in internal_customers,
    )


def fetch_subscriptions(
    api_key: str, show_emails: bool = False, internal_customers: frozenset[str] = frozenset()
) -> list[RecurringSubscription]:
    """Load every subscription, past and present, so churn can be measured alongside revenue."""
    client = stripe.StripeClient(api_key)
    params: dict[str, Any] = {"status": "all", "limit": 100}
    if show_emails:
        params["expand"] = ["data.customer"]

    subscriptions = []
    for raw in client.v1.subscriptions.list(params=params).auto_paging_iter():
        mapped = subscription_from_stripe(raw.to_dict(), show_emails, internal_customers)
        if mapped is not None:
            subscriptions.append(mapped)
    return subscriptions
