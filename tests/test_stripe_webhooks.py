"""
Stripe webhook handling: renewals are found under the current API's invoice
layout, failures make Stripe retry, plan changes and ends are followed, and
unknown prices grant nothing (helvetra/backend#157).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import stripe

from app.models.subscription import SubscriptionSource, SubscriptionStatus, SubscriptionTier
from app.services import stripe_service
from app.services.stripe_service import _invoice_subscription_id


def stripe_obj(data: dict):
    return stripe.StripeObject.construct_from(data, "sk_test_x")


class TestInvoiceSubscriptionId:
    def test_current_layout(self):
        invoice = stripe_obj(
            {
                "object": "invoice",
                "parent": {
                    "type": "subscription_details",
                    "subscription_details": {"subscription": "sub_new", "metadata": {}},
                },
            }
        )
        assert _invoice_subscription_id(invoice) == "sub_new"

    def test_older_layout(self):
        assert (
            _invoice_subscription_id(stripe_obj({"object": "invoice", "subscription": "sub_old"}))
            == "sub_old"
        )

    def test_one_off_invoice(self):
        assert _invoice_subscription_id(stripe_obj({"object": "invoice", "parent": None})) is None


def db_returning(subscription):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = subscription
    db.execute.return_value = result
    return db


def recurring_sub(status="active", start=1_800_000_000, end=1_802_592_000):
    item = SimpleNamespace(
        current_period_start=start,
        current_period_end=end,
        price=SimpleNamespace(id="price_month", recurring=SimpleNamespace(usage_type="licensed")),
    )
    return SimpleNamespace(id="sub_1", status=status, items=SimpleNamespace(data=[item]))


class TestRenewal:
    async def test_renewal_updates_period_from_current_layout(self):
        sub = SimpleNamespace(
            id="row",
            status=SubscriptionStatus.PAST_DUE,
            current_period_start=None,
            current_period_end=None,
        )
        invoice = stripe_obj(
            {"object": "invoice", "parent": {"subscription_details": {"subscription": "sub_1"}}}
        )
        with patch.object(
            stripe_service.stripe.Subscription, "retrieve", return_value=recurring_sub()
        ):
            ok = await stripe_service._handle_invoice_payment_succeeded(
                db_returning(sub), SimpleNamespace(object=invoice)
            )
        assert ok and sub.status == SubscriptionStatus.ACTIVE
        assert sub.current_period_end.timestamp() == 1_802_592_000


class TestSubscriptionUpdated:
    async def test_past_due_is_recorded(self):
        sub = SimpleNamespace(
            id="row",
            status=SubscriptionStatus.ACTIVE,
            current_period_start=None,
            current_period_end=None,
        )
        ok = await stripe_service._handle_subscription_updated(
            db_returning(sub), SimpleNamespace(object=recurring_sub("past_due"))
        )
        assert ok and sub.status == SubscriptionStatus.PAST_DUE

    async def test_ended_subscription_is_handled_like_deletion(self):
        with patch.object(
            stripe_service,
            "_handle_subscription_deleted",
            new_callable=AsyncMock,
            return_value=True,
        ) as deleted:
            ok = await stripe_service._handle_subscription_updated(
                db_returning(SimpleNamespace(id="row")),
                SimpleNamespace(object=recurring_sub("unpaid")),
            )
        assert ok and deleted.await_count == 1


class TestFailuresAreRetried:
    async def test_exception_asks_for_a_retry(self):
        event = SimpleNamespace(
            id="evt_1",
            type="invoice.payment_succeeded",
            data=SimpleNamespace(object=stripe_obj({"object": "invoice"})),
        )
        row = SimpleNamespace(processed=False, error=None)
        with (
            patch.object(
                stripe_service, "check_idempotency", new_callable=AsyncMock, return_value=row
            ),
            patch.object(
                stripe_service,
                "_handle_invoice_payment_succeeded",
                new_callable=AsyncMock,
                side_effect=RuntimeError("boom"),
            ),
        ):
            result = await stripe_service.process_webhook(AsyncMock(), event)
        assert result["success"] is False and result["retry"] is True
        assert row.error == "boom"


class TestUnknownPriceGrantsNothing:
    async def test_checkout_with_foreign_price_is_refused(self):
        user = SimpleNamespace(id="u1")
        session = SimpleNamespace(customer="cus_1", subscription="sub_1")
        foreign = recurring_sub()
        foreign.items.data[0].price = SimpleNamespace(
            id="price_other", lookup_key=None, recurring=SimpleNamespace(usage_type="licensed")
        )
        with (
            patch.object(stripe_service.stripe.Subscription, "retrieve", return_value=foreign),
            patch.object(stripe_service.settings, "stripe_price_monthly_id", "price_month"),
            patch.object(stripe_service.settings, "stripe_price_yearly_id", "price_year"),
            patch.object(
                stripe_service, "get_or_create_subscription", new_callable=AsyncMock
            ) as created,
        ):
            ok = await stripe_service._handle_checkout_completed(
                db_returning(user), SimpleNamespace(object=session)
            )
        assert ok is False
        created.assert_not_awaited()


class TestSecondCheckoutRefused:
    async def test_active_helvetra_plus_blocks_new_checkout(self):
        active = SimpleNamespace(
            tier=SubscriptionTier.PRO,
            status=SubscriptionStatus.ACTIVE,
            source=SubscriptionSource.STRIPE,
        )
        with (
            patch.object(stripe_service.settings, "stripe_secret_key", "sk_test_x"),
            patch.object(stripe_service.settings, "stripe_price_monthly_id", "price_month"),
            patch.object(
                stripe_service,
                "get_or_create_subscription",
                new_callable=AsyncMock,
                return_value=active,
            ),
            patch.object(stripe_service.stripe.checkout.Session, "create") as create,
        ):
            result = await stripe_service.create_checkout_session(
                AsyncMock(), SimpleNamespace(id="u1"), "monthly"
            )
        assert result.success is False
        create.assert_not_called()
