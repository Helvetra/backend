"""
Downloads daily in-app subscription reports from the app store's reporting service.
Read-only, and keeps a local copy of each day because the store deletes reports after a year.
"""

import csv
import gzip
import io
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import httpx
from jose import jwt

REPORTS_URL = "https://api.appstoreconnect.apple.com/v1/salesReports"
REPORT_VERSION = "1_3"

SUBSCRIPTION = ("SUBSCRIPTION", "SUMMARY")
SUBSCRIPTION_EVENT = ("SUBSCRIPTION_EVENT", "SUMMARY")
SUBSCRIBER = ("SUBSCRIBER", "DETAILED")

# The service rejects tokens valid for more than 20 minutes.
_TOKEN_LIFETIME_SECONDS = 15 * 60
# A day's report appears the following day; after this many days an empty answer is final.
_SETTLED_AFTER_DAYS = 3

Row = dict[str, str]


def parse_report(payload: bytes) -> list[Row]:
    """Turn a compressed delimited report into rows keyed by column header."""
    if not payload:
        return []
    text = gzip.decompress(payload).decode("utf-8-sig")
    header = text.split("\n", 1)[0]
    delimiter = "\t" if "\t" in header else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    return [
        {(key or "").strip(): (value or "").strip() for key, value in row.items()} for row in reader
    ]


class AppStoreReports:
    """Fetches daily subscription reports, serving days already downloaded from disk."""

    def __init__(
        self, issuer_id: str, key_id: str, private_key: str, vendor_number: str, cache_dir: Path
    ) -> None:
        self._issuer_id = issuer_id
        self._key_id = key_id
        self._private_key = private_key
        self._vendor_number = vendor_number
        self._cache_dir = cache_dir
        self._token = ""
        self._token_created = 0.0
        self._client = httpx.Client(timeout=30.0)

    def _bearer_token(self) -> str:
        """Return a signed short-lived access token, renewing it shortly before it expires."""
        now = time.time()
        if not self._token or now - self._token_created > _TOKEN_LIFETIME_SECONDS - 60:
            self._token = jwt.encode(
                {
                    "iss": self._issuer_id,
                    "iat": int(now),
                    "exp": int(now) + _TOKEN_LIFETIME_SECONDS,
                    "aud": "appstoreconnect-v1",
                },
                self._private_key,
                algorithm="ES256",
                headers={"kid": self._key_id, "typ": "JWT"},
            )
            self._token_created = now
        return self._token

    def _download(self, report: tuple[str, str], day: date) -> bytes:
        """Download one day's report, returning nothing when the store has no data for it."""
        response = self._client.get(
            REPORTS_URL,
            params={
                "filter[frequency]": "DAILY",
                "filter[reportType]": report[0],
                "filter[reportSubType]": report[1],
                "filter[vendorNumber]": self._vendor_number,
                "filter[reportDate]": day.isoformat(),
                "filter[version]": REPORT_VERSION,
            },
            headers={
                "Authorization": f"Bearer {self._bearer_token()}",
                "Accept": "application/a-gzip, application/json",
            },
        )
        # The store answers "not found" both for days without sales and for days not yet
        # published, so the caller decides whether an empty day can be trusted. "Gone" means
        # the day is older than the store keeps reports for.
        if response.status_code in (404, 410):
            return b""
        if response.status_code != 200:
            raise RuntimeError(
                f"App store report {report[0]} for {day} failed with HTTP "
                f"{response.status_code}: {response.text[:300]}"
            )
        return response.content

    def _cached_path(self, report: tuple[str, str], day: date) -> Path:
        """Return where one day's report is kept on disk."""
        return self._cache_dir / f"{report[0].lower()}_{day.isoformat()}.gz"

    def daily(self, report: tuple[str, str], day: date) -> list[Row]:
        """Return the rows of one day's report, downloading it only if not kept locally."""
        cached = self._cached_path(report, day)
        if cached.exists():
            return parse_report(cached.read_bytes())

        payload = self._download(report, day)
        settled = (date.today() - day).days >= _SETTLED_AFTER_DAYS
        if payload or settled:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(payload)
        return parse_report(payload)

    def latest(self, report: tuple[str, str], on_or_before: date) -> tuple[date | None, list[Row]]:
        """Return the most recent non-empty report within a few days of the given date."""
        for offset in range(6):
            day = on_or_before - timedelta(days=offset)
            rows = self.daily(report, day)
            if rows:
                return day, rows
        return None, []

    def window(self, report: tuple[str, str], start: date, end: date) -> list[Row]:
        """Return all rows of the daily reports from start to end, both included."""
        days = (end - start).days + 1
        rows: list[Row] = []
        downloading = False
        for index in range(days):
            downloading = (
                downloading or not self._cached_path(report, start + timedelta(days=index)).exists()
            )
            if downloading and days > 60 and index % 30 == 0:
                print(f"  {report[0].lower()}: day {index + 1} of {days}", file=sys.stderr)
            rows.extend(self.daily(report, start + timedelta(days=index)))
        return rows
