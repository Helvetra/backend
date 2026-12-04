"""
Command-line revenue report: recurring revenue, history, churn and expected charges.
Run from the backend folder with `python -m scripts.revenue.report` (add `--html` for a page).
"""

import argparse
import sys
import webbrowser
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from scripts.revenue import apple_reports, apple_source, fx, stripe_source
from scripts.revenue.data import ReportData
from scripts.revenue.history import history_point, month_ends
from scripts.revenue.model import (
    ACTIVE,
    RecurringSubscription,
    add_interval,
    churn,
    expected_charges,
    paying_at,
)
from scripts.revenue.page import render_page
from scripts.revenue.render import render_text

# Yearly plans renew once in twelve months, so renewal estimates need a full year of payments.
# The store keeps daily reports for 365 days, which is as far back as this can reach.
_TRANSACTION_LOOKBACK_DAYS = 364


class ReportSettings(BaseSettings):
    """Credentials for the report, read from the environment or a local .env.revenue file.

    They live apart from the application's own settings file, which rejects unknown entries.
    """

    model_config = SettingsConfigDict(
        env_file=".env.revenue", env_file_encoding="utf-8", extra="ignore"
    )

    # A restricted key with read access to subscriptions (and customers, for --emails).
    revenue_stripe_key: str = ""
    # Comma-separated customer IDs of the team's own accounts, left out of every figure.
    revenue_exclude_customers: str = ""

    # App store reporting key (team key with access to sales reports) and vendor number.
    revenue_asc_issuer_id: str = ""
    revenue_asc_key_id: str = ""
    revenue_asc_private_key_path: str = ""
    # Alternative to the path, for servers: the key's contents, line breaks written as \n.
    revenue_asc_private_key: str = ""
    revenue_asc_vendor_number: str = ""
    revenue_cache_dir: str = ".revenue_cache"

    @property
    def internal_customers(self) -> frozenset[str]:
        """The customer IDs to leave out of the figures."""
        return frozenset(
            part.strip() for part in self.revenue_exclude_customers.split(",") if part.strip()
        )

    @property
    def private_key(self) -> str:
        """The reporting key's contents, from the environment or from the key file."""
        if self.revenue_asc_private_key:
            return self.revenue_asc_private_key.replace("\\n", "\n")
        return Path(self.revenue_asc_private_key_path).expanduser().read_text()

    @property
    def app_store_configured(self) -> bool:
        """Whether every credential needed for in-app subscription reports is present."""
        return all(
            (
                self.revenue_asc_issuer_id,
                self.revenue_asc_key_id,
                self.revenue_asc_private_key_path or self.revenue_asc_private_key,
                self.revenue_asc_vendor_number,
            )
        )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """Read the report options from the command line."""
    parser = argparse.ArgumentParser(description="Recurring revenue, churn and expected charges.")
    parser.add_argument("--churn-days", type=int, default=30, help="churn window (default 30)")
    parser.add_argument(
        "--list-days", type=int, default=90, help="itemise charges this far ahead (default 90)"
    )
    parser.add_argument(
        "--months", type=int, default=12, help="monthly forecast horizon (default 12)"
    )
    parser.add_argument(
        "--history-months", type=int, default=6, help="months of history (default 6)"
    )
    parser.add_argument(
        "--emails", action="store_true", help="show customer emails instead of customer IDs"
    )
    parser.add_argument(
        "--html", action="store_true", help="write the report as a page and open it"
    )
    parser.add_argument(
        "--html-out", metavar="PATH", help="write the page to PATH without opening it"
    )
    return parser.parse_args(argv)


def _app_store_reports(settings: ReportSettings) -> apple_source.AppStoreReports:
    """Create the report downloader from the configured credentials."""
    return apple_source.AppStoreReports(
        issuer_id=settings.revenue_asc_issuer_id,
        key_id=settings.revenue_asc_key_id,
        private_key=settings.private_key,
        vendor_number=settings.revenue_asc_vendor_number,
        cache_dir=Path(settings.revenue_cache_dir),
    )


def _load_app_store(reports: apple_source.AppStoreReports, data: ReportData) -> None:
    """Add in-app subscriptions, their estimated renewals and their churn to the report."""
    yesterday = data.now.date() - timedelta(days=1)
    window_start = yesterday - timedelta(days=data.churn_days)

    data.app_store_as_of, summary = reports.latest(apple_source.SUBSCRIPTION, yesterday)
    _, summary_at_start = reports.latest(apple_source.SUBSCRIPTION, window_start)
    events = reports.window(apple_source.SUBSCRIPTION_EVENT, window_start, yesterday)
    transactions = reports.window(
        apple_source.SUBSCRIBER, yesterday - timedelta(days=_TRANSACTION_LOOKBACK_DAYS), yesterday
    )

    data.current += apple_reports.subscriptions_from_summary(summary)
    data.renewing += apple_reports.renewals_from_transactions(transactions, data.now.date())
    data.app_store_churn = apple_reports.churn_from_events(
        events, apple_reports.paying_count(summary_at_start) if summary_at_start else None
    )


def _paying_by_month(
    data: ReportData,
    cards: list[RecurringSubscription] | None,
    reports: apple_source.AppStoreReports | None,
    months: int,
) -> list[tuple[str, dict[str, list[RecurringSubscription]]]]:
    """Find who was paying at each past month end, then add who is paying now."""
    history = []
    for day in month_ends(data.now.date(), months):
        paying: dict[str, list[RecurringSubscription]] = {}
        if cards is not None:
            end_of_day = datetime.combine(day, time.max, tzinfo=timezone.utc)
            paying[stripe_source.PROVIDER] = paying_at(cards, end_of_day)
        if reports is not None:
            _, summary = reports.latest(apple_source.SUBSCRIPTION, day)
            paying[apple_reports.PROVIDER] = [
                sub
                for sub in apple_reports.subscriptions_from_summary(summary)
                if sub.status == ACTIVE
            ]
        history.append((day.strftime("%Y-%m"), paying))

    now_paying: dict[str, list[RecurringSubscription]] = {
        provider: [] for provider in (history[-1][1] if history else {})
    }
    for sub in data.current:
        if sub.status == ACTIVE:
            now_paying.setdefault(sub.provider, []).append(sub)
    history.append(("now", now_paying))
    return history


def _load_rates(data: ReportData, currencies: set[str]) -> None:
    """Fetch exchange rates for every currency in the report and note what is approximate."""
    data.rates = fx.fetch_rates(currencies)
    if data.rates is None:
        data.notes.append("exchange rates unavailable: combined figures count CHF amounts only.")
        return
    if data.rates.as_of:
        data.notes.append(
            f"other currencies converted at reference rates of {data.rates.as_of}, "
            "also for past months."
        )
    missing = sorted(currencies - set(data.rates.per_home_unit) - {fx.HOME_CURRENCY})
    if missing:
        data.notes.append(
            f"no reference rate for {', '.join(missing)}: left out of combined figures."
        )


def collect(settings: ReportSettings, args: argparse.Namespace) -> ReportData:
    """Fetch subscriptions from every configured provider and derive the report figures."""
    data = ReportData(
        now=datetime.now(tz=timezone.utc), churn_days=args.churn_days, list_days=args.list_days
    )
    cards = None
    reports = None

    if settings.revenue_stripe_key:
        fetched = stripe_source.fetch_subscriptions(
            settings.revenue_stripe_key,
            show_emails=args.emails,
            internal_customers=settings.internal_customers,
        )
        cards = [sub for sub in fetched if not sub.internal]
        data.internal = [sub for sub in fetched if sub.internal and sub.status == ACTIVE]
        data.current += cards
        data.renewing += cards
        data.card_churn = churn(cards, data.now - timedelta(days=data.churn_days), data.now)
        data.notes.append(
            "stripe: gross amounts before payment fees, list prices. History uses each "
            "subscription's current price."
        )
    else:
        data.notes.append("stripe: not configured, skipped.")

    if settings.app_store_configured:
        reports = _app_store_reports(settings)
        _load_app_store(reports, data)
        data.notes.append(
            "apple: proceeds after commission. Renewal dates are estimated from the last "
            "payment (within a day), and the store pays out within 45 days of its fiscal "
            "month end, not on the renewal date."
        )
    else:
        data.notes.append("apple: not configured, skipped.")

    paying_by_month = _paying_by_month(data, cards, reports, args.history_months)
    currencies = {sub.currency for sub in data.current + data.renewing}
    for _, paying in paying_by_month:
        currencies |= {sub.currency for subs in paying.values() for sub in subs}
    _load_rates(data, currencies)

    data.history = [history_point(label, paying, data.rates) for label, paying in paying_by_month]
    data.charges = expected_charges(
        data.renewing, data.now, add_interval(data.now, "month", args.months)
    )
    return data


def _write_page(target: Path, page: str) -> None:
    """Replace the page in one step, so a reader never sees a half-written file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    draft = target.with_suffix(".tmp")
    draft.write_text(page, encoding="utf-8")
    draft.replace(target)


def main(argv: list[str] | None = None) -> int:
    """Print the revenue report, or write it as a page and open it in the browser."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    settings = ReportSettings()
    if not settings.revenue_stripe_key and not settings.app_store_configured:
        print("No provider configured. See .env.revenue.example for the values to set.")
        return 1

    data = collect(settings, args)
    if args.html or args.html_out:
        target = Path(args.html_out or Path(settings.revenue_cache_dir) / "revenue.html")
        _write_page(target, render_page(data))
        print(f"Written to {target.resolve()}")
        if args.html:
            webbrowser.open(target.resolve().as_uri())
    else:
        print(render_text(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
