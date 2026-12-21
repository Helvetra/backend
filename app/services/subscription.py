"""
Subscription management service.
Handles tier limits, usage tracking, and credit operations.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tiers import Tier, get_tier_config
from app.models.subscription import (
    CreditBalance,
    CreditTransaction,
    Subscription,
    SubscriptionProduct,
    SubscriptionSource,
    SubscriptionStatus,
    SubscriptionTier,
    UsagePeriod,
)
from app.models.user import User


@dataclass
class UsageStatus:
    """Current usage status for a user."""

    product: SubscriptionProduct
    tier: SubscriptionTier
    status: SubscriptionStatus
    characters_used: int
    characters_limit: int
    credits_remaining: int
    can_translate: bool
    period_start: datetime | None
    period_end: datetime | None


@dataclass
class UsageReservation:
    """Characters set aside for one translation, and where they were taken from."""

    granted: bool
    from_period: int
    from_credits: int
    status: UsageStatus


async def _lock_user(db: AsyncSession, user_id: uuid.UUID) -> None:
    """
    Hold the user's row until the transaction ends. Everything that creates or
    charges the user's subscription and usage rows goes through this lock, so
    parallel requests cannot create duplicates or overwrite each other.
    """
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())


async def _find_subscription(
    db: AsyncSession, user_id: uuid.UUID, product: SubscriptionProduct
) -> Subscription | None:
    """Look up the user's subscription for one product."""
    result = await db.execute(
        select(Subscription).where(
            Subscription.user_id == user_id,
            Subscription.product == product,
        )
    )
    return result.scalar_one_or_none()


async def get_or_create_subscription(
    db: AsyncSession,
    user_id: uuid.UUID,
    product: SubscriptionProduct = SubscriptionProduct.CONSUMER,
) -> Subscription:
    """Get existing subscription or create a default one for the given product."""
    subscription = await _find_subscription(db, user_id, product)

    if subscription is None:
        # Two first requests can arrive together: create under the user lock
        # and look again, so only one of them inserts the row.
        await _lock_user(db, user_id)
        subscription = await _find_subscription(db, user_id, product)

    if subscription is None:
        default_tier = (
            SubscriptionTier.BUSINESS if product == SubscriptionProduct.B2B
            else SubscriptionTier.FREE
        )
        subscription = Subscription(
            user_id=user_id,
            product=product,
            tier=default_tier,
            status=SubscriptionStatus.ACTIVE,
        )
        db.add(subscription)
        await db.flush()

    return subscription


async def get_current_usage_period(db: AsyncSession, user_id: uuid.UUID) -> UsagePeriod | None:
    """Get the active usage period for a user."""
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(UsagePeriod).where(
            UsagePeriod.user_id == user_id,
            UsagePeriod.period_start <= now,
            UsagePeriod.period_end > now,
        )
    )
    return result.scalar_one_or_none()


async def get_or_create_usage_period(
    db: AsyncSession, user_id: uuid.UUID, tier: SubscriptionTier
) -> UsagePeriod:
    """Get current usage period or create one for the current month."""
    period = await get_current_usage_period(db, user_id)

    if period is None:
        # Same as for subscriptions: a duplicate period row would make every
        # later lookup fail for the rest of the month.
        await _lock_user(db, user_id)
        period = await get_current_usage_period(db, user_id)

    if period is None:
        now = datetime.now(timezone.utc)
        period_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        # Calculate end of month
        if now.month == 12:
            period_end = period_start.replace(year=now.year + 1, month=1)
        else:
            period_end = period_start.replace(month=now.month + 1)

        # Map SubscriptionTier to Tier for config lookup
        tier_key = Tier(tier.value)
        config = get_tier_config(tier_key)

        period = UsagePeriod(
            user_id=user_id,
            period_start=period_start,
            period_end=period_end,
            characters_used=0,
            characters_limit=config.period_limit,
        )
        db.add(period)
        await db.flush()

    return period


async def get_credit_balance(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Get current credit balance for a user."""
    result = await db.execute(select(CreditBalance).where(CreditBalance.user_id == user_id))
    balance = result.scalar_one_or_none()
    return balance.balance if balance else 0


async def get_usage_status(db: AsyncSession, user_id: uuid.UUID) -> UsageStatus:
    """Get complete usage status for a user."""
    subscription = await get_or_create_subscription(db, user_id)
    period = await get_or_create_usage_period(db, user_id, subscription.tier)
    credits = await get_credit_balance(db, user_id)

    # User can translate if within limit or has credits
    remaining_in_period = period.characters_limit - period.characters_used
    can_translate = remaining_in_period > 0 or credits > 0

    # Use subscription billing dates if available (e.g. Stripe sets them
    # on checkout/invoice events), otherwise fall back to the rolling
    # monthly usage-period dates.
    billing_start = subscription.current_period_start or period.period_start
    billing_end = subscription.current_period_end or period.period_end

    return UsageStatus(
        product=subscription.product,
        tier=subscription.tier,
        status=subscription.status,
        characters_used=period.characters_used,
        characters_limit=period.characters_limit,
        credits_remaining=credits,
        can_translate=can_translate,
        period_start=billing_start,
        period_end=billing_end,
    )


async def _lock_usage_rows(
    db: AsyncSession, user_id: uuid.UUID
) -> tuple[UsagePeriod, CreditBalance | None]:
    """
    Load the user's usage period and credit balance with row locks held until
    the transaction ends, so concurrent requests see each other's usage.
    """
    await _lock_user(db, user_id)
    subscription = await get_or_create_subscription(db, user_id)
    period = await get_or_create_usage_period(db, user_id, subscription.tier)
    # Re-read under lock: the row loaded above may already be stale if another
    # request of the same user charged it in the meantime.
    period = (
        await db.execute(
            select(UsagePeriod)
            .where(UsagePeriod.id == period.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    balance = (
        await db.execute(
            select(CreditBalance)
            .where(CreditBalance.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return period, balance


async def reserve_usage(db: AsyncSession, user_id: uuid.UUID, characters: int) -> UsageReservation:
    """
    Set characters aside for one translation before it runs, taking from the
    period allowance first, then from credits. Commits, so the reservation is
    visible to the user's other requests while the translation is in flight.
    Not granted when neither allowance nor credits are left.
    """
    period, balance = await _lock_usage_rows(db, user_id)
    credits = balance.balance if balance else 0
    remaining = max(0, period.characters_limit - period.characters_used)

    if remaining <= 0 and credits <= 0:
        usage = await get_usage_status(db, user_id)
        await db.rollback()
        return UsageReservation(granted=False, from_period=0, from_credits=0, status=usage)

    # A request larger than what is left is still served: it takes whatever
    # allowance and credits remain. The next request finds nothing left.
    from_period = min(characters, remaining)
    from_credits = min(characters - from_period, credits)
    period.characters_used += from_period
    if from_credits > 0:
        balance.balance -= from_credits
        db.add(
            CreditTransaction(user_id=user_id, amount=-from_credits, transaction_type="usage")
        )

    await db.flush()
    usage = await get_usage_status(db, user_id)
    await db.commit()
    return UsageReservation(
        granted=True, from_period=from_period, from_credits=from_credits, status=usage
    )


async def release_usage(
    db: AsyncSession, user_id: uuid.UUID, reservation: UsageReservation
) -> None:
    """Give reserved characters back after a translation that did not succeed."""
    if not reservation.granted or (reservation.from_period == 0 and reservation.from_credits == 0):
        return
    period, balance = await _lock_usage_rows(db, user_id)
    period.characters_used = max(0, period.characters_used - reservation.from_period)
    if reservation.from_credits > 0 and balance is not None:
        balance.balance += reservation.from_credits
        db.add(
            CreditTransaction(
                user_id=user_id, amount=reservation.from_credits, transaction_type="refund"
            )
        )
    await db.commit()


async def add_credits(
    db: AsyncSession,
    user_id: uuid.UUID,
    amount: int,
    external_id: str | None = None,
) -> int:
    """
    Add credits to user balance (from top-up purchase).
    Returns new balance.
    """
    result = await db.execute(select(CreditBalance).where(CreditBalance.user_id == user_id))
    balance = result.scalar_one_or_none()

    if balance is None:
        balance = CreditBalance(user_id=user_id, balance=amount)
        db.add(balance)
    else:
        balance.balance += amount

    # Log the transaction
    transaction = CreditTransaction(
        user_id=user_id,
        amount=amount,
        transaction_type="purchase",
        external_id=external_id,
    )
    db.add(transaction)

    await db.flush()
    return balance.balance


async def sync_usage_period_limit(
    db: AsyncSession, user_id: uuid.UUID, tier: SubscriptionTier
) -> None:
    """Update the current usage period's character limit to match the subscription tier."""
    period = await get_current_usage_period(db, user_id)
    if period:
        tier_key = Tier(tier.value)
        config = get_tier_config(tier_key)
        period.characters_limit = config.period_limit


async def update_subscription_tier(
    db: AsyncSession,
    user_id: uuid.UUID,
    tier: SubscriptionTier,
    external_id: str | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
) -> Subscription:
    """
    Update user subscription tier (from payment webhook).
    Also updates the usage period limit if tier changes.
    """
    subscription = await get_or_create_subscription(db, user_id)

    old_tier = subscription.tier
    subscription.tier = tier
    subscription.status = SubscriptionStatus.ACTIVE
    subscription.external_id = external_id
    subscription.current_period_start = period_start
    subscription.current_period_end = period_end

    if old_tier != tier:
        await sync_usage_period_limit(db, user_id, tier)

    await db.flush()
    return subscription


async def bind_apple_purchase(db: AsyncSession, user_id: uuid.UUID, transaction) -> bool:
    """
    Attach an active App Store purchase to an account, so the account gets the
    purchased plan and its monthly limit. A purchase belongs to one account:
    returns False, changing nothing, if another account already holds it. A
    paid plan from another provider is left untouched.
    """
    holder = (
        await db.execute(
            select(Subscription).where(
                Subscription.source == SubscriptionSource.APPLE,
                Subscription.external_id == transaction.original_transaction_id,
                Subscription.user_id != user_id,
            )
        )
    ).first()
    if holder is not None:
        return False

    subscription = await get_or_create_subscription(db, user_id)
    paid_elsewhere = (
        subscription.tier != SubscriptionTier.FREE
        and subscription.source not in (None, SubscriptionSource.APPLE)
    )
    if paid_elsewhere:
        return True

    tier = SubscriptionTier(transaction.tier)
    changed = (
        subscription.tier != tier
        or subscription.source != SubscriptionSource.APPLE
        or subscription.external_id != transaction.original_transaction_id
        or subscription.current_period_end != transaction.expires_date
    )
    if changed:
        subscription.tier = tier
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.source = SubscriptionSource.APPLE
        subscription.external_id = transaction.original_transaction_id
        subscription.current_period_start = transaction.purchase_date
        subscription.current_period_end = transaction.expires_date
        await sync_usage_period_limit(db, user_id, tier)
        await db.flush()
    return True


async def end_lapsed_apple_subscription(db: AsyncSession, subscription: Subscription) -> bool:
    """
    Return an App Store plan to the free plan once its paid period is over and
    the app no longer presents an active purchase. Returns whether it changed.
    """
    lapsed = (
        subscription.source == SubscriptionSource.APPLE
        and subscription.tier != SubscriptionTier.FREE
        and subscription.current_period_end is not None
        and subscription.current_period_end <= datetime.now(timezone.utc)
    )
    if not lapsed:
        return False
    subscription.tier = SubscriptionTier.FREE
    subscription.status = SubscriptionStatus.ACTIVE
    subscription.source = None
    subscription.external_id = None
    await sync_usage_period_limit(db, subscription.user_id, SubscriptionTier.FREE)
    await db.flush()
    return True
