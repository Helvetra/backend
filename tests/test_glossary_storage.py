"""Glossary storage: validation, limits and endpoints (helvetra/backend#170)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_current_user
from app.core.database import get_db
from app.main import app
from app.services import glossary
from app.services.glossary import GlossaryError, clean_forms


class TestCleanForms:
    def test_translated_term_needs_two_languages(self):
        assert clean_forms({"de": " Gemeinderat ", "fr": "conseil  communal"}, False) == {
            "de": "Gemeinderat",
            "fr": "conseil communal",
        }
        with pytest.raises(GlossaryError, match="two languages"):
            clean_forms({"de": "Gemeinderat", "fr": "  "}, False)

    def test_kept_term_has_exactly_one_form(self):
        assert clean_forms({"en": "Helvetra Sync"}, True) == {"en": "Helvetra Sync"}
        with pytest.raises(GlossaryError):
            clean_forms({"en": "Helvetra Sync", "de": "Helvetra Sync"}, True)

    def test_unknown_language_and_long_terms_are_refused(self):
        with pytest.raises(GlossaryError) as e:
            clean_forms({"xx": "a", "de": "b"}, False)
        assert e.value.code == "UNSUPPORTED_LANGUAGE"
        with pytest.raises(GlossaryError) as e:
            clean_forms({"de": "a" * 201, "fr": "b"}, False)
        assert e.value.code == "GLOSSARY_TERM_TOO_LONG"


class TestEntryLimit:
    async def test_limits_per_plan(self):
        for tier, b2b, expected in (
            ("free", False, 5),
            ("free", True, 10_000),
            ("pro", False, 10_000),
        ):
            sub = SimpleNamespace(tier=glossary.SubscriptionTier(tier))
            with (
                patch.object(
                    glossary, "get_or_create_subscription", new_callable=AsyncMock, return_value=sub
                ),
                patch.object(
                    glossary,
                    "has_active_b2b_subscription",
                    new_callable=AsyncMock,
                    return_value=b2b,
                ),
            ):
                assert await glossary.entry_limit(AsyncMock(), uuid4()) == expected


@pytest.fixture
def client():
    user = SimpleNamespace(id=uuid4())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    yield TestClient(app)
    app.dependency_overrides.clear()


class TestEndpoints:
    def test_limit_reached_is_403_with_code(self, client):
        with patch.object(
            glossary,
            "create_entry",
            new_callable=AsyncMock,
            side_effect=GlossaryError("GLOSSARY_LIMIT_REACHED", "limit"),
        ):
            r = client.post("/api/v1/glossary", json={"forms": {"de": "a", "fr": "b"}})
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "GLOSSARY_LIMIT_REACHED"

    def test_duplicate_is_409(self, client):
        with patch.object(
            glossary,
            "create_entry",
            new_callable=AsyncMock,
            side_effect=GlossaryError("GLOSSARY_DUPLICATE", "dup"),
        ):
            r = client.post("/api/v1/glossary", json={"forms": {"de": "a", "fr": "b"}})
        assert r.status_code == 409

    def test_other_users_entry_is_not_found(self, client):
        with patch.object(
            glossary,
            "delete_entry",
            new_callable=AsyncMock,
            side_effect=GlossaryError("GLOSSARY_ENTRY_NOT_FOUND", "no"),
        ):
            r = client.delete(f"/api/v1/glossary/{uuid4()}")
        assert r.status_code == 404

    def test_requires_sign_in(self):
        assert TestClient(app).get("/api/v1/glossary").status_code == 401

    def test_import_too_large_is_413(self, client):
        r = client.post(
            "/api/v1/glossary/import",
            content=b"de,fr\n" + b"a,b\n" * 600_000,
            headers={"Content-Type": "text/csv"},
        )
        assert r.status_code == 413
