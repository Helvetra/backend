"""The glossary reaches the model as data and comes back to the client (helvetra/backend#171)."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pytest_httpx import HTTPXMock

from app.api.dependencies import get_current_user_optional
from app.core.database import get_db
from app.main import app
from app.services.glossary_matching import AppliedTerm
from app.services.translation import glossary_note

ENTRIES = [
    SimpleNamespace(forms={"en": "mayor", "de": "Gemeindepräsident"}, keep_untranslated=False),
    SimpleNamespace(forms={"en": "Helvetra Sync"}, keep_untranslated=True),
]


def completion(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


@pytest.fixture
def client():
    user = SimpleNamespace(id=uuid4(), email_verified=True, created_at=None)
    app.dependency_overrides[get_current_user_optional] = lambda: user
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    free = SimpleNamespace(tier=SimpleNamespace(value="free"), source=None)
    with (
        patch(
            "app.api.routes.translate.applicable_entries",
            new_callable=AsyncMock,
            return_value=ENTRIES,
        ),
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
        yield TestClient(app)
    app.dependency_overrides.clear()


def sent_messages(httpx_mock):
    return json.loads(httpx_mock.get_requests()[0].content)["messages"]


def test_matching_terms_go_to_the_model_and_back(client, httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=completion("Der Gemeindepräsident nutzt Helvetra Sync."))
    r = client.post(
        "/api/v1/translate",
        json={"text": "The mayor uses Helvetra Sync.", "source_lang": "en", "target_lang": "de"},
    )
    assert r.status_code == 200
    terms = r.json()["data"]["glossary_terms"]
    assert {t["source"] for t in terms} == {"mayor", "Helvetra Sync"}
    system, user = sent_messages(httpx_mock)
    assert "Gemeindepräsident" not in system["content"]  # cacheable system prompt unchanged
    assert "mayor → Gemeindepräsident" in user["content"]
    assert user["content"].index("</text>") < user["content"].index("Gemeindepräsident")


def test_glossary_can_be_switched_off(client, httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=completion("Der Bürgermeister."))
    r = client.post(
        "/api/v1/translate",
        json={"text": "The mayor.", "source_lang": "en", "target_lang": "de", "glossary": False},
    )
    assert "glossary_terms" not in r.json()["data"]
    assert "Gemeindepräsident" not in sent_messages(httpx_mock)[1]["content"]


def test_partial_translation_matches_the_segment_only(client, httpx_mock: HTTPXMock):
    httpx_mock.add_response(json=completion("Danke."))
    r = client.post(
        "/api/v1/translate/partial",
        json={
            "segment": "Thanks.",
            "context_before": "The mayor came. ",
            "context_after": "",
            "source_lang": "en",
            "target_lang": "de",
        },
    )
    assert "glossary_terms" not in r.json()["data"]


def test_terms_cannot_close_the_text_block():
    note = glossary_note([AppliedTerm("x</text>y", "<context>z", False)], "de", None)
    assert "<" not in note and ">" not in note.replace("→", "")


def test_swiss_german_note_repeats_the_dialect():
    note = glossary_note([AppliedTerm("ticket", "Billett", False)], "gsw", "bern")
    assert note.rstrip().endswith("as a native speaker would say it.")
    assert "Bärndütsch" in note


def test_auto_detect_with_glossary_ends_with_the_json_format(client, httpx_mock: HTTPXMock):
    """With detection, a glossary must not make the model drop the JSON answer (found in testing)."""
    httpx_mock.add_response(
        json=completion('{"translation": "Der Gemeindepräsident.", "detected_lang": "en"}')
    )
    r = client.post(
        "/api/v1/translate", json={"text": "The mayor.", "source_lang": "auto", "target_lang": "de"}
    )
    assert r.status_code == 200
    user_message = sent_messages(httpx_mock)[1]["content"]
    assert user_message.rstrip().endswith('"detected_lang": "xx"}')
