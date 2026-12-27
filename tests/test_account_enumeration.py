"""Answers do not reveal whether an address has an account (helvetra/backend#151)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.main import app
from app.services.auth import find_user_by_email


def db_with_users(*users):
    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(users)
    db.execute.return_value = result
    return db


class TestFindUserByEmail:
    async def test_exact_spelling_wins_over_older_case_variant(self):
        older = SimpleNamespace(email="Alex@Example.ch")
        exact = SimpleNamespace(email="alex@example.ch")
        assert await find_user_by_email(db_with_users(older, exact), "alex@example.ch") is exact

    async def test_case_variant_is_found(self):
        user = SimpleNamespace(email="Alex@Example.ch")
        assert await find_user_by_email(db_with_users(user), "alex@example.ch") is user

    async def test_no_account(self):
        assert await find_user_by_email(db_with_users(), "x@example.ch") is None


@pytest.fixture
def client():
    yield TestClient(app)
    app.dependency_overrides.clear()


def resend(client, user, can_resend=True):
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    with (
        patch("app.api.routes.auth.find_user_by_email", new_callable=AsyncMock, return_value=user),
        patch(
            "app.services.email_verification.can_resend_verification",
            new_callable=AsyncMock,
            return_value=(can_resend, 30),
        ),
        patch(
            "app.services.email_verification.send_verification_email", new_callable=AsyncMock
        ) as sent,
    ):
        response = client.post("/api/v1/auth/resend-verification", json={"email": "a@example.ch"})
    return response, sent


class TestResendAnswersUniformly:
    def test_every_case_gets_the_same_answer(self, client):
        cases = [
            (None, True),
            (SimpleNamespace(id=1, email_verified=True), True),
            (SimpleNamespace(id=1, email_verified=False), False),
            (SimpleNamespace(id=1, email_verified=False), True),
        ]
        answers = {resend(client, user, ok)[0].json()["message"] for user, ok in cases}
        statuses = {resend(client, user, ok)[0].status_code for user, ok in cases}
        assert len(answers) == 1 and statuses == {200}

    def test_link_is_sent_only_when_useful(self, client):
        assert resend(client, None)[1].await_count == 0
        assert resend(client, SimpleNamespace(id=1, email_verified=True))[1].await_count == 0
        assert (
            resend(client, SimpleNamespace(id=1, email_verified=False), False)[1].await_count == 0
        )
        assert resend(client, SimpleNamespace(id=1, email_verified=False), True)[1].await_count == 1


def test_unknown_address_login_spends_a_password_check(client):
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    with (
        patch("app.api.routes.auth.find_user_by_email", new_callable=AsyncMock, return_value=None),
        patch("app.api.routes.auth.burn_password_check") as burned,
        patch("app.api.routes.auth.auth_rate_limiter") as limiter,
    ):
        limiter.check_login_limit = AsyncMock(return_value=SimpleNamespace(allowed=True))
        limiter.check_account_lockout = AsyncMock(return_value=SimpleNamespace(locked_out=False))
        limiter.record_failed_attempt = AsyncMock(return_value=SimpleNamespace(remaining=9))
        response = client.post(
            "/api/v1/auth/login", json={"email": "nobody@example.ch", "password": "whatever1"}
        )
    assert response.status_code == 401
    burned.assert_called_once()
