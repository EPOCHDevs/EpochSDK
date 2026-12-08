from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from langgraph_sdk.client import LangGraphClient
from mcp import Client
from platform_research_fixture import answer_id, answer_source, supervisor_with_research
from stratifyx import AsyncStratifyX
from test_responses import example

from epoch_sdk import EpochError
from epoch_sdk.workflow_mcp import create_server


def published_answer():
    record = example()
    record["sources"] = [answer_source(record["primary_execution_id"])]
    return record


@asynccontextmanager
async def clients(*, wrong_identity=False, denied=False, qualified=False):
    calls = []
    record = published_answer()
    if qualified:
        record["reuse_limitation"] = "retired_response_plan"
        record["content"]["qualifications"] = [{
            "name": "coverage",
            "description": "Observed source coverage",
            "value": {"observed": 7, "expected": 8, "zero": 0, "available": False, "unknown": None},
        }]
    if wrong_identity:
        record["response_id"] = answer_id("another-answer")

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "GET"
        path = "/api/v1/integration/answers/" + published_answer()["response_id"]
        assert request.url.path in {path, f"{path}/versions/1"}
        assert request.headers["Authorization"] == "Bearer fixture"
        if denied:
            return httpx.Response(403, json={"error": "Forbidden", "message": "Access denied"})
        return httpx.Response(200, json=record)

    def no_graph(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Reading a published answer must not invoke the supervisor")

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http,
        httpx.AsyncClient(transport=httpx.MockTransport(no_graph)) as graph_http,
    ):
        backend = AsyncStratifyX(
            base_url="https://backend.invalid", token="fixture", httpx_client=http
        )
        yield supervisor_with_research(LangGraphClient(graph_http), backend), calls


def test_sdk_and_mcp_read_the_same_pinned_platform_answer():
    async def scenario():
        async with clients() as (sdk, calls), Client(create_server(sdk)) as mcp:
            record = published_answer()
            version = record["version"]
            response_id = record["response_id"]
            saved = await sdk.response(response_id, version=version)
            assert saved.to_wire() == record
            read = await mcp.call_tool("epoch_read", {"response_id": response_id, "version": version})
            assert not read.is_error
            assert read.structured_content == saved.to_wire()
            assert len(calls) == 2
            assert all(call.url.path.endswith(f"/{response_id}/versions/{version}") for call in calls)

    asyncio.run(scenario())


def test_sdk_and_mcp_preserve_all_qualification_facts():
    async def scenario():
        async with clients(qualified=True) as (sdk, _), Client(create_server(sdk)) as mcp:
            saved = await sdk.response(published_answer()["response_id"], version=1)
            assert saved.content.qualifications[0].value == {
                "observed": 7, "expected": 8, "zero": 0, "available": False, "unknown": None,
            }
            read = await mcp.call_tool("epoch_read", {"response_id": saved.response_id, "version": 1})
            assert not read.is_error
            assert read.structured_content == saved.to_wire()

    asyncio.run(scenario())


def test_another_answer_cannot_be_returned_as_the_requested_response():
    async def scenario():
        async with clients(wrong_identity=True) as (sdk, _):
            with pytest.raises(EpochError) as error:
                await sdk.response(published_answer()["response_id"])
            assert error.value.error.code == "INVALID_STATE"
            assert error.value.execution_id is None

    asyncio.run(scenario())


def test_mcp_keeps_access_failure_separate_from_protocol_failure():
    async def scenario():
        async with clients(denied=True) as (sdk, _), Client(create_server(sdk)) as mcp:
            result = await mcp.call_tool("epoch_read", {"response_id": published_answer()["response_id"]})
            assert not result.is_error
            assert result.structured_content["error"]["code"] == "FORBIDDEN"
            assert "execution_id" not in result.structured_content

    asyncio.run(scenario())
