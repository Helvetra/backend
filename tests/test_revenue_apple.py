"""
Unit tests for the in-app subscription side of the revenue report.
Report rows are built by hand and the store's reporting service is mocked.
"""

import gzip
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from scripts.revenue import apple_source
from scripts.revenue.apple_reports import (
    churn_from_events,
    paying_count,
    renewals_from_transactions,
    subscriptions_from_summary,
)
from scripts.revenue.model import ACTIVE, PAST_DUE, TRIALING, recurring_revenue

TODAY = date(2026, 12, 3)


def _summary_row(**overrides) -> dict[str, str]:
    row = {
        "Subscription Name": "Pro Monthly",
        "Standard Subscription Duration": "1 Month",
        "Developer Proceeds": "7.65",
        "Proceeds Currency": "CHF",
        "Active Standard Price Subscriptions": "0",
    }
    row.update(overrides)
    return row


def _transaction(**overrides) -> dict[str, str]:
    row = {
        "Event Date": "2026-11-20",
        "Subscription Name": "Pro Monthly",
        "Subscription Group ID": "group1",
        "Standard Subscription Duration": "1 Month",
        "Customer Price": "9",
        "Developer Proceeds": "7.65",
        "Proceeds Currency": "CHF",
        "Subscriber ID": "1234567890",
        "Refund": "",
        "Units": "1",
    }
    row.update(overrides)
    return row


class TestSubscriptionsFromSummary:
    def test_yearly_proceeds_are_spread_over_twelve_months(self):
        rows = [
            _summary_row(**{"Active Standard Price Subscriptions": "2"}),
            _summary_row(
                **{
                    "Subscription Name": "Pro Yearly",
                    "Standard Subscription Duration": "1 Year",
                    "Developer Proceeds": "76.50",
                    "Active Standard Price Subscriptions": "1",
                }
            ),
        ]
        subs = subscriptions_from_summary(rows)
        assert len(subs) == 3
        assert recurring_revenue(subs) == {"CHF": Decimal("21.675")}
        assert paying_count(rows) == 3

    def test_trials_and_billing_retry_are_not_paying(self):
        rows = [
            _summary_row(
                **{
                    "Active Standard Price Subscriptions": "1",
                    "Active Free Trial Introductory Offer Subscriptions": "2",
                    "Billing Retry": "1",
                }
            )
        ]
        statuses = sorted(sub.status for sub in subscriptions_from_summary(rows))
        assert statuses == sorted([ACTIVE, TRIALING, TRIALING, PAST_DUE])
        assert paying_count(rows) == 1

    def test_headers_match_regardless_of_capitalisation(self):
        rows = [_summary_row(**{"Active Pay As You Go Introductory Offer Subscriptions": "1"})]
        assert paying_count(rows) == 1


class TestChurnFromEvents:
    def test_cancellations_and_refunds_count_and_renewals_do_not(self):
        rows = [
            {
                "Event": "Cancel",
                "Subscription Name": "Pro Monthly",
                "Quantity": "2",
                "Consecutive Paid Periods": "3",
            },
            {
                "Event": "Canceled from Billing Retry",
                "Subscription Name": "Pro Yearly",
                "Quantity": "1",
                "Consecutive Paid Periods": "1",
            },
            {
                "Event": "Refund",
                "Subscription Name": "Pro Monthly",
                "Quantity": "1",
                "Consecutive Paid Periods": "1",
            },
            {
                "Event": "Renew",
                "Subscription Name": "Pro Monthly",
                "Quantity": "5",
                "Consecutive Paid Periods": "4",
            },
            {
                "Event": "Subscribe",
                "Subscription Name": "Pro Monthly",
                "Quantity": "1",
                "Consecutive Paid Periods": "1",
            },
        ]
        summary = churn_from_events(rows, paying_at_start=8)
        assert summary.lost_by_plan == {"Pro Monthly": 3, "Pro Yearly": 1}
        assert summary.rate == Decimal("0.5")

    def test_cancel_without_a_paid_period_is_an_unconverted_trial(self):
        rows = [
            {
                "Event": "Cancel",
                "Subscription Name": "Pro Monthly",
                "Quantity": "1",
                "Consecutive Paid Periods": "0",
            }
        ]
        summary = churn_from_events(rows, paying_at_start=None)
        assert summary.lost == 0
        assert summary.trials_not_converted == 1
        assert summary.rate is None


class TestRenewalsFromTransactions:
    def test_next_renewal_is_one_interval_after_last_payment(self):
        rows = [_transaction(**{"Event Date": "2026-10-20"}), _transaction()]
        (sub,) = renewals_from_transactions(rows, TODAY)
        assert sub.next_charge_at == datetime(2026, 12, 20, tzinfo=timezone.utc)
        assert sub.period_amount == Decimal("7.65")
        assert sub.reference == "subscriber 567890"

    def test_yearly_plan_renews_a_year_later(self):
        rows = [
            _transaction(**{"Event Date": "2026-02-10", "Standard Subscription Duration": "1 Year"})
        ]
        (sub,) = renewals_from_transactions(rows, TODAY)
        assert sub.next_charge_at == datetime(2027, 2, 10, tzinfo=timezone.utc)

    def test_missed_renewal_means_the_subscription_lapsed(self):
        rows = [_transaction(**{"Event Date": "2026-09-20"})]
        assert renewals_from_transactions(rows, TODAY) == []

    def test_renewal_inside_the_report_lag_is_assumed_paid(self):
        rows = [_transaction(**{"Event Date": "2026-11-01"})]
        (sub,) = renewals_from_transactions(rows, TODAY)
        assert sub.next_charge_at == datetime(2027, 1, 1, tzinfo=timezone.utc)

    def test_refunded_last_payment_is_dropped(self):
        rows = [_transaction(), _transaction(**{"Customer Price": "-9", "Refund": "Yes"})]
        assert renewals_from_transactions(rows, TODAY) == []

    def test_plan_change_keeps_only_the_latest_plan(self):
        rows = [
            _transaction(**{"Event Date": "2026-11-10"}),
            _transaction(
                **{
                    "Event Date": "2026-11-25",
                    "Subscription Name": "Pro Yearly",
                    "Standard Subscription Duration": "1 Year",
                    "Developer Proceeds": "76.50",
                }
            ),
        ]
        (sub,) = renewals_from_transactions(rows, TODAY)
        assert sub.plan == "Pro Yearly"


@pytest.fixture
def reports(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return apple_source.AppStoreReports("issuer", "KEYID", pem, "12345", tmp_path)


def _gzip_tsv(*lines: str) -> bytes:
    return gzip.compress("\n".join(lines).encode())


class TestAppStoreReports:
    OLD_DAY = date.today() - timedelta(days=30)

    def test_report_is_parsed_and_then_served_from_disk(self, reports, httpx_mock):
        httpx_mock.add_response(content=_gzip_tsv("Subscription Name\tQuantity", "Pro Monthly\t2"))
        expected = [{"Subscription Name": "Pro Monthly", "Quantity": "2"}]
        assert reports.daily(apple_source.SUBSCRIPTION_EVENT, self.OLD_DAY) == expected
        assert reports.daily(apple_source.SUBSCRIPTION_EVENT, self.OLD_DAY) == expected
        (request,) = httpx_mock.get_requests()
        assert request.url.params["filter[reportDate]"] == self.OLD_DAY.isoformat()
        assert request.headers["Authorization"].startswith("Bearer ")

    def test_settled_day_without_data_is_remembered(self, reports, httpx_mock):
        httpx_mock.add_response(status_code=404)
        assert reports.daily(apple_source.SUBSCRIBER, self.OLD_DAY) == []
        assert reports.daily(apple_source.SUBSCRIBER, self.OLD_DAY) == []
        assert len(httpx_mock.get_requests()) == 1

    def test_day_older_than_the_store_keeps_is_empty(self, reports, httpx_mock):
        httpx_mock.add_response(status_code=410)
        assert reports.daily(apple_source.SUBSCRIBER, date.today() - timedelta(days=400)) == []

    def test_recent_day_without_data_is_asked_again(self, reports, httpx_mock):
        httpx_mock.add_response(status_code=404)
        httpx_mock.add_response(status_code=404)
        yesterday = date.today() - timedelta(days=1)
        reports.daily(apple_source.SUBSCRIBER, yesterday)
        reports.daily(apple_source.SUBSCRIBER, yesterday)
        assert len(httpx_mock.get_requests()) == 2

    def test_other_errors_are_raised_with_the_store_message(self, reports, httpx_mock):
        httpx_mock.add_response(status_code=403, text="forbidden for this key")
        with pytest.raises(RuntimeError, match="HTTP 403.*forbidden for this key"):
            reports.daily(apple_source.SUBSCRIPTION, self.OLD_DAY)
