"""
The gathered figures of one revenue report run.
Collected once, then rendered either as terminal text or as a page.
"""

from dataclasses import dataclass, field
from datetime import date, datetime

from scripts.revenue.apple_reports import AppStoreChurn
from scripts.revenue.fx import Rates
from scripts.revenue.history import HistoryPoint
from scripts.revenue.model import ChurnSummary, ExpectedCharge, RecurringSubscription


@dataclass
class ReportData:
    """Everything the report shows: subscriptions, churn, history, forecast and caveats."""

    now: datetime
    churn_days: int
    list_days: int
    current: list[RecurringSubscription] = field(default_factory=list)
    renewing: list[RecurringSubscription] = field(default_factory=list)
    internal: list[RecurringSubscription] = field(default_factory=list)
    card_churn: ChurnSummary | None = None
    app_store_churn: AppStoreChurn | None = None
    app_store_as_of: date | None = None
    history: list[HistoryPoint] = field(default_factory=list)
    charges: list[ExpectedCharge] = field(default_factory=list)
    rates: Rates | None = None
    notes: list[str] = field(default_factory=list)
