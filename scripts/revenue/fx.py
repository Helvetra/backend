"""
Converts multi-currency totals into the home currency using public daily reference rates.
Used only for an approximate combined figure; per-currency amounts stay exact.
"""

from dataclasses import dataclass
from decimal import Decimal

import httpx

RATES_URL = "https://api.frankfurter.dev/v1/latest"
HOME_CURRENCY = "CHF"


@dataclass(frozen=True)
class Rates:
    """Units of each foreign currency that one unit of the home currency buys."""

    per_home_unit: dict[str, Decimal]
    as_of: str

    def needed_for(self, amounts: dict[str, Decimal]) -> bool:
        """Whether the amounts include anything other than the home currency."""
        return any(currency != HOME_CURRENCY for currency in amounts)

    def to_home(self, amounts: dict[str, Decimal]) -> tuple[Decimal, list[str]]:
        """Add amounts up in the home currency, naming the currencies that have no rate."""
        total = Decimal(0)
        missing = []
        for currency, amount in sorted(amounts.items()):
            if currency == HOME_CURRENCY:
                total += amount
            elif currency in self.per_home_unit:
                total += amount / self.per_home_unit[currency]
            else:
                missing.append(currency)
        return total, missing

    def describe(self, amounts: dict[str, Decimal]) -> str:
        """Format the approximate home-currency total, such as '≈ CHF 28.51'."""
        total, missing = self.to_home(amounts)
        text = f"≈ {HOME_CURRENCY} {total:,.2f}"
        if missing:
            text += f" (without {', '.join(missing)}: no rate)"
        return text


def fetch_rates(currencies: set[str]) -> Rates | None:
    """Look up today's reference rates for the given currencies, or None if unavailable."""
    foreign = sorted(currencies - {HOME_CURRENCY})
    if not foreign:
        return Rates({}, "")
    try:
        response = httpx.get(
            RATES_URL, params={"base": HOME_CURRENCY, "symbols": ",".join(foreign)}, timeout=10.0
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    rates = {code: Decimal(str(rate)) for code, rate in data.get("rates", {}).items()}
    return Rates(rates, str(data.get("date", "")))


def in_home(amounts: dict[str, Decimal], rates: Rates | None) -> Decimal:
    """Total in the home currency, counting only home-currency amounts when rates are missing."""
    if rates is None:
        return amounts.get(HOME_CURRENCY, Decimal(0))
    return rates.to_home(amounts)[0]
