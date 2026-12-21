import json

import httpx
import pytest
from pydantic import ValidationError

from epoch_sdk.forward import ForwardSessionClient
from epoch_sdk.forward_types import CreateForwardSession, ForwardApproval1

MONITOR = "a" * 32
OPTIONS = {"mode": "alert", "approval": {"level": "new_trades"}, "starting_cash": 100000,
           "period": {"kind": "expanding", "start": "2024-01-02"}}
REQUEST = {"operation_id": "forward-1", "options": OPTIONS}
RESULT = {"id": "b" * 32, "monitor_id": MONITOR, "operation_id": "forward-1", "options": OPTIONS,
          "state": "active", "created_at": 1, "last_refresh": 2, "last_run": "run-2",
          "last_processed_bar_ns": "1704672000000000000", "book_sha256": "c" * 64}


@pytest.mark.asyncio
async def test_forward_session_lifecycle_uses_the_public_monitor_contract():
    calls = []

    def handle(request: httpx.Request):
        assert request.headers["authorization"] == "Bearer test-token"
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        return httpx.Response(200, json=RESULT)

    client = ForwardSessionClient("https://api.test.epoch.trade", "test-token", transport=httpx.MockTransport(handle))
    try:
        session = await client.create(MONITOR, CreateForwardSession.model_validate(REQUEST))
        assert session.monitor_id == MONITOR
        assert session.last_processed_bar_ns == RESULT["last_processed_bar_ns"]
        await client.read(MONITOR)
        await client.change_approval(MONITOR, ForwardApproval1(level="every_order"))
        await client.pause(MONITOR)
        await client.resume(MONITOR)
        await client.stop(MONITOR)
        assert [item[0] for item in calls] == ["POST", "GET", "PATCH", "POST", "POST", "POST"]
        assert calls[0][2] == REQUEST
        assert calls[3][1].endswith("/forward-session/pause")
        assert calls[5][1].endswith("/forward-session/stop")
        with pytest.raises(ValueError, match="Invalid monitor ID"):
            await client.read("../secret")
        with pytest.raises(ValidationError):
            CreateForwardSession.model_validate({**REQUEST, "options": {**OPTIONS, "mode": "paper"}})
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_forward_session_rejects_foreign_response():
    client = ForwardSessionClient("https://api.test.epoch.trade", "test-token",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={**RESULT, "monitor_id": "e" * 32})))
    try:
        with pytest.raises(ValueError, match="another monitor"):
            await client.read(MONITOR)
    finally:
        await client.aclose()
