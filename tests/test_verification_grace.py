"""
New accounts get 48 hours with the full Basic plan; after that, until the
email is verified, they translate with the limits of a visitor without
account (helvetra/backend#149).
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pytest_httpx import HTTPXMock

from app.api.dependencies import get_current_user_optional
from app.core.database import get_db
from app.main import app
from app.services import verification_grace as grace
from app.services.usage_tracker import UsageResult, anonymous_usage_tracker

NOW = datetime.now(timezone.utc)


def account(verified=False, created=NOW - timedelta(days=5)):
    return SimpleNamespace(id=uuid4(), email_verified=verified, created_at=created)


class TestDeadline:
    def test_new_account_has_48_hours(self):
        user = account(created=NOW - timedelta(hours=47))
        later = NOW - timedelta(days=30)
        with patch.object(grace, "GRACE_INTRODUCED_AT", later):
            self._check(user)

    def _check(self, user):
        assert grace.verification_deadline(user) == NOW + timedelta(hours=1)
        assert grace.verification_overdue(user, now=NOW) is False
        assert grace.verification_overdue(user, now=NOW + timedelta(hours=2)) is True

    def test_verified_account_has_no_deadline(self):
        assert grace.verification_deadline(account(verified=True)) is None
        assert grace.verification_overdue(account(verified=True), now=NOW) is False

    def test_older_accounts_get_48_hours_from_introduction(self):
        old = account(created=datetime(2026, 6, 1, tzinfo=timezone.utc))
        assert grace.verification_deadline(old) == grace.GRACE_INTRODUCED_AT + timedelta(hours=48)

    def test_message_follows_the_device_language(self):
        assert "Basic-Plan" in grace.verification_required_message("de-CH,de;q=0.9")
        assert "1'000" in grace.verification_required_message("fr-CH")
        assert "1,000" in grace.verification_required_message("")


def completion(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


@pytest.fixture
def as_user():
    def sign_in(user):
        app.dependency_overrides[get_current_user_optional] = lambda: user
        app.dependency_overrides[get_db] = lambda: AsyncMock()
        return TestClient(app)

    yield sign_in
    app.dependency_overrides.clear()


def post(client, text, headers=None):
    free = SimpleNamespace(tier=SimpleNamespace(value="free"), source=None)
    with (
        patch(
            "app.api.routes.translate.get_or_create_subscription",
            new_callable=AsyncMock,
            return_value=free,
        ),
        patch(
            "app.api.routes.translate.reserve_usage",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(granted=True, from_period=1, from_credits=0),
        ),
    ):
        return client.post(
            "/api/v1/translate",
            headers=headers or {},
            json={"text": text, "source_lang": "en", "target_lang": "de"},
        )


class TestTranslateAfterGrace:
    def test_overdue_account_with_long_text_is_asked_to_verify(
        self, as_user, httpx_mock: HTTPXMock
    ):
        overdue = account(created=datetime(2026, 6, 1, tzinfo=timezone.utc))
        with patch.object(grace, "GRACE_INTRODUCED_AT", NOW - timedelta(days=3)):
            response = post(as_user(overdue), "a" * 450, {"Accept-Language": "it"})
        assert response.status_code == 403
        error = response.json()["error"]
        assert error["code"] == "EMAIL_VERIFICATION_REQUIRED"
        assert "piano Basic" in error["message"]
        assert httpx_mock.get_requests() == []

    def test_overdue_account_is_counted_weekly(self, as_user, httpx_mock: HTTPXMock):
        httpx_mock.add_response(json=completion("Hallo"))
        overdue = account(created=datetime(2026, 6, 1, tzinfo=timezone.utc))
        ok = UsageResult(
            allowed=True,
            characters_used=5,
            characters_limit=1000,
            characters_remaining=995,
            reset_at=9999999999,
        )
        with (
            patch.object(grace, "GRACE_INTRODUCED_AT", NOW - timedelta(days=3)),
            patch.object(
                anonymous_usage_tracker,
                "check_and_record_unverified_usage",
                new_callable=AsyncMock,
                return_value=ok,
            ) as counted,
        ):
            response = post(as_user(overdue), "Hello")
        assert response.status_code == 200
        counted.assert_awaited_once_with(str(overdue.id), 5, grace.UNVERIFIED_WEEKLY_LIMIT)

    def test_account_within_grace_keeps_basic_limits(self, as_user, httpx_mock: HTTPXMock):
        httpx_mock.add_response(json=completion("Hallo"))
        fresh = account(created=datetime.now(timezone.utc) - timedelta(hours=2))
        with patch.object(
            anonymous_usage_tracker, "check_and_record_unverified_usage", new_callable=AsyncMock
        ) as counted:
            response = post(as_user(fresh), "a" * 450)
        assert response.status_code == 200
        counted.assert_not_awaited()

    def test_verified_account_is_never_limited(self, as_user, httpx_mock: HTTPXMock):
        httpx_mock.add_response(json=completion("Hallo"))
        verified = account(verified=True, created=datetime(2026, 1, 1, tzinfo=timezone.utc))
        assert post(as_user(verified), "a" * 450).status_code == 200


class TestLimitsEndpoint:
    def test_reports_reduced_limits_when_overdue(self, as_user):
        overdue = account(created=datetime(2026, 6, 1, tzinfo=timezone.utc))
        free = SimpleNamespace(tier=SimpleNamespace(value="free"))
        with (
            patch.object(grace, "GRACE_INTRODUCED_AT", NOW - timedelta(days=3)),
            patch(
                "app.api.routes.subscription.get_or_create_subscription",
                new_callable=AsyncMock,
                return_value=free,
            ),
        ):
            data = as_user(overdue).get("/api/v1/subscription/limits").json()
        assert data["verification_required"] is True
        assert data["max_chars_per_request"] == 400 and data["period_type"] == "weekly"
