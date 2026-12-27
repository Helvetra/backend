"""Deleting an account stops all billing first (helvetra/backend#156)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api.dependencies import get_current_user
from app.core.database import get_db
from app.main import app
from app.services import stripe_service
from app.services.csrf import require_csrf


def delete_with(cancel_ok: bool):
    user = SimpleNamespace(id=uuid4(), email="a@example.ch", stripe_customer_id="cus_1")
    db = AsyncMock()
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[require_csrf] = lambda: None
    try:
        with patch.object(
            stripe_service,
            "cancel_all_customer_subscriptions",
            new_callable=AsyncMock,
            return_value=cancel_ok,
        ):
            response = TestClient(app).delete("/api/v1/auth/account")
    finally:
        app.dependency_overrides.clear()
    return response, db


def test_account_is_kept_when_billing_cannot_be_stopped():
    response, db = delete_with(False)
    assert response.status_code == 503
    db.delete.assert_not_awaited()


def test_account_is_deleted_after_billing_stopped():
    response, db = delete_with(True)
    assert response.status_code == 200
    db.delete.assert_awaited_once()


def test_every_live_subscription_is_cancelled():
    subs = [
        SimpleNamespace(id="sub_consumer", status="active"),
        SimpleNamespace(id="sub_api", status="past_due"),
        SimpleNamespace(id="sub_old", status="canceled"),
    ]
    listing = SimpleNamespace(auto_paging_iter=lambda: iter(subs))
    with (
        patch.object(stripe_service.stripe.Subscription, "list", return_value=listing),
        patch.object(stripe_service.stripe.Subscription, "cancel") as cancel,
    ):
        assert stripe_service._cancel_all_customer_subscriptions("cus_1") is True
    assert [c.args[0] for c in cancel.call_args_list] == ["sub_consumer", "sub_api"]
