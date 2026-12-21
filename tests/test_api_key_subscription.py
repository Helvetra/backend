"""
API keys are only as valid as the subscription behind them, and the free
trial is granted once per account (helvetra/backend#148).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_current_user
from app.core.database import get_db
from app.core.tiers import Tier
from app.main import app
from app.services import stripe_b2b


@pytest.fixture
def api():
    """A client whose API key resolves to an existing user."""
    user = SimpleNamespace(id=uuid4(), stripe_customer_id="cus_1")
    db = AsyncMock()
    found = MagicMock()
    found.scalar_one_or_none.return_value = user
    db.execute.return_value = found
    app.dependency_overrides[get_db] = lambda: db
    with patch(
        "app.services.api_key.resolve_api_key",
        new_callable=AsyncMock,
        return_value=SimpleNamespace(user_id=user.id),
    ):
        yield TestClient(app)
    app.dependency_overrides.clear()


class TestKeyNeedsUsableSubscription:
    """A valid key is refused when its owner has no usable API subscription."""

    def test_key_without_subscription_is_refused(self, api):
        with patch(
            "app.services.api_key.get_usable_b2b_subscription",
            new_callable=AsyncMock,
            return_value=None,
        ):
            response = api.get("/api/public/v1/usage", headers={"X-API-Key": "hv_live_x"})

        assert response.status_code == 403
        assert response.json()["error"]["code"] == "SUBSCRIPTION_INACTIVE"

    def test_key_with_subscription_passes_authentication(self, api):
        usable = SimpleNamespace(tier=SimpleNamespace(value="business"))
        with patch(
            "app.services.api_key.get_usable_b2b_subscription",
            new_callable=AsyncMock,
            return_value=usable,
        ):
            response = api.get("/api/public/v1/languages", headers={"X-API-Key": "hv_live_x"})

        assert response.status_code == 200


class TestTrialOnlyOnce:
    """The checkout carries the trial only for a first-time API customer."""

    def _session_kwargs(self, allow_trial: bool) -> dict:
        with (
            patch.object(stripe_b2b.settings, "stripe_secret_key", "sk_test_x"),
            patch.object(stripe_b2b, "resolve_price_by_lookup", return_value="price_1"),
            patch.object(stripe_b2b.stripe.checkout.Session, "create") as create,
        ):
            create.return_value = SimpleNamespace(id="cs_1", url="https://checkout.example/session")
            stripe_b2b.create_b2b_checkout_session(
                customer_id="cus_1",
                tier=Tier.BUSINESS,
                success_url="https://helvetra.ch/ok",
                cancel_url="https://helvetra.ch/cancel",
                allow_trial=allow_trial,
            )
        return create.call_args.kwargs

    def test_first_subscription_gets_the_trial(self):
        assert self._session_kwargs(True)["subscription_data"] == {"trial_period_days": 14}

    def test_returning_customer_gets_no_trial(self):
        assert self._session_kwargs(False)["subscription_data"] is None


class TestCheckoutRoute:
    """The checkout route decides the trial from the account's history."""

    @pytest.fixture
    def signed_in(self):
        user = SimpleNamespace(id=uuid4(), stripe_customer_id="cus_1", email="a@example.com")
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_db] = lambda: AsyncMock()
        yield TestClient(app)
        app.dependency_overrides.clear()

    def _post(self, client, active: bool, had: bool):
        with (
            patch(
                "app.api.routes.payments.has_active_b2b_subscription",
                new_callable=AsyncMock,
                return_value=active,
            ),
            patch(
                "app.api.routes.payments.has_had_b2b_subscription",
                new_callable=AsyncMock,
                return_value=had,
            ),
            patch(
                "app.api.routes.payments.get_or_create_stripe_customer",
                new_callable=AsyncMock,
                return_value="cus_1",
            ),
            patch(
                "app.api.routes.payments.create_b2b_checkout_session",
                return_value=SimpleNamespace(success=True, gateway_url="https://x", error=None),
            ) as create,
        ):
            response = client.post(
                "/api/v1/payments/create-b2b-gateway", json={"tier": "business"}
            )
        return response, create

    def test_new_customer_is_offered_the_trial(self, signed_in):
        response, create = self._post(signed_in, active=False, had=False)
        assert response.status_code == 200
        assert create.call_args.kwargs["allow_trial"] is True

    def test_former_customer_is_not_offered_the_trial(self, signed_in):
        response, create = self._post(signed_in, active=False, had=True)
        assert response.status_code == 200
        assert create.call_args.kwargs["allow_trial"] is False

    def test_active_customer_cannot_start_a_second_subscription(self, signed_in):
        response, create = self._post(signed_in, active=True, had=True)
        assert response.status_code == 400
        create.assert_not_called()
