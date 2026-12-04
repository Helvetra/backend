"""
Unit tests for the revenue report arithmetic and the card-subscription mapping.
Nothing here touches the network: subscriptions are built by hand or from plain dicts.
"""

from datetime import datetime, timezone
from decimal import Decimal

from scripts.revenue.charts import Column, column_chart
from scripts.revenue.data import ReportData
from scripts.revenue.fx import Rates
from scripts.revenue.history import history_point, month_ends
from scripts.revenue.model import (
    ACTIVE,
    CANCELLED,
    PAST_DUE,
    TRIALING,
    RecurringSubscription,
    add_interval,
    charges_by_month,
    churn,
    expected_charges,
    paying_at,
    recurring_revenue,
)
from scripts.revenue.page import render_page
from scripts.revenue.render import render_recurring, render_text
from scripts.revenue.stripe_source import subscription_from_stripe


def _utc(year: int, month: int, day: int) -> datetime:
    return datetime(year, month, day, tzinfo=timezone.utc)


def _ts(year: int, month: int, day: int) -> int:
    return int(_utc(year, month, day).timestamp())


def _sub(**overrides) -> RecurringSubscription:
    defaults = dict(
        provider="stripe",
        reference="cus_1",
        plan="pro_monthly",
        currency="CHF",
        period_amount=Decimal("9"),
        interval_unit="month",
        interval_count=1,
        status=ACTIVE,
        started_at=_utc(2026, 1, 15),
        next_charge_at=_utc(2026, 12, 15),
    )
    defaults.update(overrides)
    return RecurringSubscription(**defaults)


def _yearly(**overrides) -> RecurringSubscription:
    return _sub(plan="pro_yearly", period_amount=Decimal("90"), interval_unit="year", **overrides)


class TestRecurringRevenue:
    def test_yearly_plan_counts_one_twelfth_per_month(self):
        assert recurring_revenue([_sub(), _yearly()]) == {"CHF": Decimal("16.5")}

    def test_only_active_subscriptions_count(self):
        subs = [_sub(), _sub(status=TRIALING), _sub(status=PAST_DUE), _sub(status=CANCELLED)]
        assert recurring_revenue(subs) == {"CHF": Decimal("9")}
        assert recurring_revenue(subs, PAST_DUE) == {"CHF": Decimal("9")}

    def test_currencies_are_kept_apart(self):
        subs = [_sub(), _sub(currency="EUR", period_amount=Decimal("8"))]
        assert recurring_revenue(subs) == {"CHF": Decimal("9"), "EUR": Decimal("8")}

    def test_subscription_scheduled_to_cancel_still_counts(self):
        assert recurring_revenue([_sub(cancels_at=_utc(2026, 12, 15))]) == {"CHF": Decimal("9")}


class TestAddInterval:
    def test_month_end_is_clamped(self):
        assert add_interval(_utc(2027, 1, 31), "month", 1) == _utc(2027, 2, 28)

    def test_year_rolls_over(self):
        assert add_interval(_utc(2026, 12, 3), "month", 1) == _utc(2027, 1, 3)
        assert add_interval(_utc(2026, 12, 3), "year", 1) == _utc(2027, 12, 3)


class TestChurn:
    WINDOW = (_utc(2026, 11, 3), _utc(2026, 12, 3))

    def test_rate_is_lost_over_paying_at_window_start(self):
        subs = [
            _sub(),
            _sub(),
            _sub(),
            _sub(status=CANCELLED, ended_at=_utc(2026, 11, 20)),
        ]
        summary = churn(subs, *self.WINDOW)
        assert summary.paying_at_start == 4
        assert len(summary.lost) == 1
        assert summary.rate == Decimal("0.25")
        assert summary.lost_monthly == {"CHF": Decimal("9")}

    def test_customer_gone_before_window_is_ignored(self):
        summary = churn([_sub(status=CANCELLED, ended_at=_utc(2026, 10, 1))], *self.WINDOW)
        assert summary.paying_at_start == 0
        assert summary.lost == []
        assert summary.rate is None

    def test_trial_that_never_paid_is_not_churn(self):
        trial = _sub(status=CANCELLED, ended_at=_utc(2026, 11, 10), ever_paid=False)
        summary = churn([_sub(), trial], *self.WINDOW)
        assert summary.lost == []
        assert summary.trials_not_converted == 1
        assert summary.paying_at_start == 1

    def test_scheduled_cancellation_is_reported_as_leaving(self):
        summary = churn([_sub(cancels_at=_utc(2026, 12, 15))], *self.WINDOW)
        assert summary.lost == []
        assert len(summary.leaving) == 1


class TestExpectedCharges:
    NOW = _utc(2026, 12, 3)

    def test_monthly_repeats_and_yearly_appears_once(self):
        subs = [_sub(), _yearly(next_charge_at=_utc(2027, 1, 20))]
        charges = expected_charges(subs, self.NOW, _utc(2027, 3, 3))
        assert [(c.due_at, c.amount) for c in charges] == [
            (_utc(2026, 12, 15), Decimal("9")),
            (_utc(2027, 1, 15), Decimal("9")),
            (_utc(2027, 1, 20), Decimal("90")),
            (_utc(2027, 2, 15), Decimal("9")),
        ]

    def test_month_end_charge_returns_to_its_day_after_february(self):
        sub = _sub(next_charge_at=_utc(2027, 1, 29))
        charges = expected_charges([sub], self.NOW, _utc(2027, 4, 1))
        assert [c.due_at for c in charges] == [
            _utc(2027, 1, 29),
            _utc(2027, 2, 28),
            _utc(2027, 3, 29),
        ]

    def test_no_charge_at_or_after_scheduled_cancellation(self):
        sub = _sub(cancels_at=_utc(2027, 1, 15))
        charges = expected_charges([sub], self.NOW, _utc(2027, 6, 1))
        assert [c.due_at for c in charges] == [_utc(2026, 12, 15)]

    def test_trial_is_flagged_on_first_charge_only(self):
        sub = _sub(status=TRIALING, next_charge_at=_utc(2026, 12, 10), ever_paid=False)
        charges = expected_charges([sub], self.NOW, _utc(2027, 2, 1))
        assert [c.first_charge_after_trial for c in charges] == [True, False]

    def test_past_due_and_cancelled_are_not_forecast(self):
        subs = [_sub(status=PAST_DUE), _sub(status=CANCELLED, ended_at=_utc(2026, 11, 1))]
        assert expected_charges(subs, self.NOW, _utc(2027, 6, 1)) == []

    def test_monthly_totals_group_by_calendar_month(self):
        subs = [_sub(), _yearly(next_charge_at=_utc(2027, 1, 20))]
        charges = expected_charges(subs, self.NOW, _utc(2027, 2, 1))
        assert charges_by_month(charges) == {
            "2026-12": {"CHF": Decimal("9")},
            "2027-01": {"CHF": Decimal("99")},
        }


def _stripe_sub(**overrides) -> dict:
    data = {
        "id": "sub_1",
        "status": "active",
        "customer": "cus_1",
        "start_date": _ts(2026, 6, 1),
        "cancel_at": None,
        "cancel_at_period_end": False,
        "ended_at": None,
        "trial_end": None,
        "discounts": [],
        "items": {
            "data": [
                {
                    "quantity": 1,
                    "current_period_end": _ts(2026, 12, 1),
                    "price": {
                        "id": "price_base",
                        "lookup_key": "b2b_business_base",
                        "currency": "chf",
                        "unit_amount": 3900,
                        "recurring": {
                            "interval": "month",
                            "interval_count": 1,
                            "usage_type": "licensed",
                        },
                    },
                },
                {
                    "current_period_end": _ts(2026, 12, 1),
                    "price": {
                        "id": "price_overage",
                        "currency": "chf",
                        "unit_amount": None,
                        "recurring": {
                            "interval": "month",
                            "interval_count": 1,
                            "usage_type": "metered",
                        },
                    },
                },
            ]
        },
    }
    data.update(overrides)
    return data


class TestSubscriptionFromStripe:
    def test_usage_based_item_is_left_out_of_recurring_amount(self):
        sub = subscription_from_stripe(_stripe_sub())
        assert sub is not None
        assert sub.period_amount == Decimal("39")
        assert sub.currency == "CHF"
        assert sub.plan == "b2b_business_base"
        assert sub.status == ACTIVE
        assert sub.next_charge_at == _utc(2026, 12, 1)

    def test_cancel_at_period_end_sets_cancellation_date(self):
        sub = subscription_from_stripe(_stripe_sub(cancel_at_period_end=True))
        assert sub is not None
        assert sub.cancels_at == _utc(2026, 12, 1)

    def test_trial_charges_first_at_trial_end_and_has_not_paid(self):
        sub = subscription_from_stripe(_stripe_sub(status="trialing", trial_end=_ts(2026, 12, 10)))
        assert sub is not None
        assert sub.status == TRIALING
        assert sub.next_charge_at == _utc(2026, 12, 10)
        assert sub.ever_paid is False

    def test_cancelled_during_trial_never_paid(self):
        sub = subscription_from_stripe(
            _stripe_sub(status="canceled", trial_end=_ts(2026, 6, 15), ended_at=_ts(2026, 6, 10))
        )
        assert sub is not None
        assert sub.status == CANCELLED
        assert sub.ever_paid is False

    def test_never_completed_checkout_is_skipped(self):
        assert subscription_from_stripe(_stripe_sub(status="incomplete_expired")) is None

    def test_email_shown_only_on_request(self):
        data = _stripe_sub(customer={"id": "cus_1", "email": "someone@example.com"})
        assert subscription_from_stripe(data).reference == "cus_1"
        assert subscription_from_stripe(data, show_emails=True).reference == "someone@example.com"


class TestHomeCurrencyTotals:
    RATES = Rates({"AUD": Decimal("2")}, "2026-12-04")

    def test_foreign_amounts_are_converted_and_added(self):
        total, missing = self.RATES.to_home({"CHF": Decimal("10"), "AUD": Decimal("6")})
        assert total == Decimal("13")
        assert missing == []

    def test_currency_without_a_rate_is_named_not_guessed(self):
        total, missing = self.RATES.to_home({"CHF": Decimal("10"), "NGN": Decimal("500")})
        assert total == Decimal("10")
        assert missing == ["NGN"]

    def test_combined_line_appears_only_with_foreign_currency(self):
        assert not any("MRR in CHF" in line for line in render_recurring([_sub()], self.RATES))
        mixed = [_sub(), _sub(currency="AUD", period_amount=Decimal("6"))]
        assert "  MRR in CHF  ≈ CHF 12.00" in render_recurring(mixed, self.RATES)


class TestHistory:
    def test_month_ends_are_the_previous_months_oldest_first(self):
        assert month_ends(datetime(2027, 2, 10).date(), 3) == [
            datetime(2026, 11, 30).date(),
            datetime(2026, 12, 31).date(),
            datetime(2027, 1, 31).date(),
        ]

    def test_paying_at_follows_start_and_end_dates(self):
        early = _sub(started_at=_utc(2026, 3, 1))
        late = _sub(started_at=_utc(2026, 9, 1))
        gone = _sub(started_at=_utc(2026, 3, 1), status=CANCELLED, ended_at=_utc(2026, 7, 1))
        trial = _sub(status=TRIALING, ever_paid=False)
        subs = [early, late, gone, trial]
        assert paying_at(subs, _utc(2026, 6, 30)) == [early, gone]
        assert paying_at(subs, _utc(2026, 9, 30)) == [early, late]

    def test_point_converts_each_provider_to_home_currency(self):
        rates = Rates({"AUD": Decimal("2")}, "2026-12-04")
        paying = {"stripe": [_sub()], "apple": [_sub(currency="AUD", period_amount=Decimal("6"))]}
        point = history_point("2026-11", paying, rates)
        assert point.monthly == {"stripe": Decimal("9"), "apple": Decimal("3")}
        assert point.total == Decimal("12")
        assert point.subscribers == {"stripe": 1, "apple": 1}


class TestRenderedReport:
    def _data(self) -> ReportData:
        subs = [_sub(reference="<cus_1>"), _yearly(next_charge_at=_utc(2027, 1, 20))]
        now = _utc(2026, 12, 3)
        return ReportData(
            now=now,
            churn_days=30,
            list_days=90,
            current=subs,
            renewing=subs,
            card_churn=churn(subs, _utc(2026, 11, 3), now),
            history=[history_point("2026-11", {"stripe": subs}, None)],
            charges=expected_charges(subs, now, _utc(2027, 3, 1)),
            notes=["a note"],
        )

    def test_text_report_has_every_section(self):
        text = render_text(self._data())
        for heading in ("RECURRING REVENUE", "HISTORY", "CHURN", "EXPECTED CHARGES", "NOTES"):
            assert heading in text

    def test_page_shows_headline_figure_and_escapes_customer_text(self):
        page = render_page(self._data())
        assert "CHF 16.50" in page
        assert "&lt;cus_1&gt;" in page
        assert "<cus_1>" not in page
        assert "http" not in page.replace("http://www.w3.org", "")

    def test_chart_draws_one_segment_per_provider_with_an_amount(self):
        columns = [
            Column("2026-10", {"stripe": Decimal("10"), "apple": Decimal("5")}),
            Column("2026-11", {"stripe": Decimal("10"), "apple": Decimal("0")}),
        ]
        chart = column_chart(columns, ["stripe", "apple"], "CHF")
        assert chart.count("<path") == 3
        assert "2026-10: CHF 15.00" in chart


class TestInternalCustomers:
    def test_listed_customer_is_marked_internal(self):
        mine = subscription_from_stripe(_stripe_sub(), internal_customers=frozenset({"cus_1"}))
        other = subscription_from_stripe(_stripe_sub(), internal_customers=frozenset({"cus_2"}))
        expanded = subscription_from_stripe(
            _stripe_sub(customer={"id": "cus_1", "email": "someone@example.com"}),
            internal_customers=frozenset({"cus_1"}),
        )
        assert mine.internal and expanded.internal
        assert not other.internal

    def test_own_accounts_are_shown_apart_from_the_totals(self):
        lines = render_recurring([_sub()], internal=[_sub(internal=True)])
        assert "  MRR  CHF 9.00" in lines
        assert "  Own accounts, not counted anywhere: 1 (CHF 9.00 per month)" in lines
