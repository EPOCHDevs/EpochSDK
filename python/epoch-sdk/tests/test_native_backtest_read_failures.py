"""Exercise the installed Native client against the approved backtest read failures."""
from __future__ import annotations

import asyncio

import httpx
import pytest
from pydantic import BaseModel
from stratifyx import AsyncStratifyX
from stratifyx.core.api_error import ApiError

EXECUTION = "controlled-execution"
TOKEN = "fixture-only"
QUERY = {"page": "2", "sort_key": "quantity", "sort_direction": "desc"}
TIMESTAMP = "2026-12-08T00:00:00Z"
CONFLICT = {
    "error": "BadRequest",
    "message": "The accepted run generation changed",
    "timestamp": TIMESTAMP,
}
OUTAGE = {
    "error": "InternalServerError",
    "message": "The accepted run chart metadata is invalid",
    "timestamp": TIMESTAMP,
}


def wire_body(error: ApiError):
    body = error.body
    if isinstance(body, BaseModel):
        return body.model_dump(mode="json", by_alias=True, exclude_none=True)
    return body


@pytest.mark.parametrize("resource", ["orders", "positions"])
@pytest.mark.parametrize("max_retries", [None, 0])
def test_generation_conflict_keeps_error_then_an_explicit_fresh_read(resource, max_retries):
    async def scenario():
        requests = []
        generation = "first"

        def respond(request):
            requests.append((
                request.method, request.url.path, dict(request.url.params),
                request.headers["authorization"],
            ))
            if generation == "conflict":
                return httpx.Response(409, json=CONFLICT)
            quantity = 2 if generation == "first" else 12
            return httpx.Response(
                200, json={"items": [{"index": 25, "quantity": quantity}], "page": 2, "total_pages": 4}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = AsyncStratifyX(base_url="https://native.invalid", token=TOKEN, httpx_client=http)
            read = (
                client.studies_orders.get_orders_tabular_json if resource == "orders"
                else client.studies_positions.get_positions_tabular_json
            )

            async def read_page(options=None):
                return await read(
                    EXECUTION, page=2, sort_key="quantity", sort_direction="desc",
                    request_options=options,
                )

            first = await read_page()
            generation = "conflict"
            options = None if max_retries is None else {"max_retries": max_retries}
            with pytest.raises(ApiError) as failed:
                await read_page(options)
            assert failed.value.status_code == 409
            assert wire_body(failed.value) == CONFLICT
            assert len(requests) == (4 if max_retries is None else 2)

            generation = "second"
            fresh = await read_page({"max_retries": 0})
            assert first.items[0].quantity == 2
            assert fresh.items[0].quantity == 12
            assert first.page == fresh.page == 2
            assert first.total_pages == fresh.total_pages == 4
            assert fresh.items[0].index == 25

        expected = (
            "GET", f"/api/v1/studies/executions/{EXECUTION}/{resource}", QUERY, f"Bearer {TOKEN}"
        )
        assert requests == [expected] * (5 if max_retries is None else 3)

    asyncio.run(scenario())


def test_persistent_metadata_outage_is_bounded_and_never_decodes_as_empty():
    async def scenario():
        requests = []

        def respond(request):
            requests.append((request.method, request.url.path, request.headers["authorization"]))
            return httpx.Response(503, json=OUTAGE)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = AsyncStratifyX(base_url="https://native.invalid", token=TOKEN, httpx_client=http)
            with pytest.raises(ApiError) as failed:
                await client.studies_analytics.get_analytics_metadata(EXECUTION)
            assert failed.value.status_code == 503
            assert wire_body(failed.value) == OUTAGE

        assert requests == [
            ("GET", f"/api/v1/studies/executions/{EXECUTION}/analytics/metadata", f"Bearer {TOKEN}")
        ] * 3

    asyncio.run(scenario())
