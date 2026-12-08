"""The Platform commit owns terminal state and the pinned answer revision."""

import asyncio
from copy import deepcopy

import httpx
import pytest
from test_ordinary_native_completion import RESEARCH, client, job, no_graph, records

from epoch_sdk.errors import EpochError
from epoch_sdk.research import ResearchCompleted


async def read_answer(change):
    research, native, answer = records()
    research["graph_run_id"] = "run-1"
    # The Native producer can advance later without changing this research pin.
    native["output_revision"]["version"] = 2
    latest = deepcopy(answer)
    latest["version"] = 2
    latest["content"]["outputs"][0]["value"] = 8
    pinned = deepcopy(answer)
    if change == "version":
        pinned = latest
    elif change == "thread":
        pinned["thread_id"] = "another-thread"
    elif change == "request":
        pinned["research_request_id"] = "req_" + "e" * 32

    calls = []
    answer_path = f"/api/v1/integration/answers/{answer['response_id']}"

    def serve(request):
        calls.append(request.url.path)
        assert request.method == "GET"
        return httpx.Response(200, json={
            f"/api/v1/integration/requests/{RESEARCH}": research,
            f"{answer_path}/versions/1": pinned,
            "/api/v1/studies/executions/ordinary": job(),
        }[request.url.path])

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http,
        httpx.AsyncClient(base_url="https://graph.invalid", transport=httpx.MockTransport(no_graph)) as graph,
    ):
        result = await client(http, graph).research_status(RESEARCH)
        assert isinstance(result, ResearchCompleted)
        assert result.response.to_wire() == answer
        assert f"{answer_path}/versions/1" in calls and f"{answer_path}/versions/2" not in calls


def test_committed_answer_is_reopened_by_pin_without_observing_graph_or_native_status():
    asyncio.run(read_answer(None))


@pytest.mark.parametrize("change", ["version", "thread", "request"])
def test_a_different_platform_answer_cannot_replace_the_committed_pin(change):
    with pytest.raises(EpochError) as error:
        asyncio.run(read_answer(change))
    assert error.value.error.code in {"INVALID_STATE", "OUTPUT_VALIDATION_FAILED"}
