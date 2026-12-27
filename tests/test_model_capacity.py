"""Service-wide limits on model use answer "busy" without calling the model (backend#153)."""

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from pytest_httpx import HTTPXMock

from app.main import app
from app.services import translation
from app.services.usage_tracker import anonymous_usage_tracker


def test_daily_limit_refuses_without_model_call(httpx_mock: HTTPXMock):
    with patch.object(
        anonymous_usage_tracker, "count_model_call", new_callable=AsyncMock,
        return_value=translation.settings.model_daily_call_limit + 5,
    ):
        response = TestClient(app).post(
            "/api/v1/translate", json={"text": "Hello", "source_lang": "en", "target_lang": "de"}
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "UPSTREAM_BUSY"
    assert httpx_mock.get_requests() == []


async def test_no_free_slot_is_busy(monkeypatch):
    import asyncio

    import pytest

    monkeypatch.setattr(translation, "MODEL_SLOT_WAIT_SECONDS", 0.05)
    slots = translation._get_model_slots()
    taken = 0
    while not slots.locked():
        await slots.acquire()
        taken += 1
    try:
        with pytest.raises(translation.ModelCapacityError):
            await translation._call_model("s", "u", "k", 0.1)
    finally:
        for _ in range(taken):
            slots.release()
    assert taken == translation.settings.model_max_concurrent_calls
    await asyncio.sleep(0)
