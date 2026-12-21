from __future__ import annotations

from platform_research_fixture import supervisor_with_research

import asyncio
import copy
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from langgraph_sdk.client import LangGraphClient
from mcp import Client
from stratifyx import AsyncStratifyX
from test_supervisor import INTERRUPT, RUN, job

from epoch_sdk import EpochError, RunRequest
from epoch_sdk.research import EpochClient, ResearchCompleted, ResearchError
from epoch_sdk.supervisor import Answer, Answers, NeedsInput, SupervisorClient
from epoch_sdk.workflow_mcp import create_server

REQUEST_ID = "req_" + "1" * 32
THREAD = "e5007dd1-72eb-5070-b662-9a4f50e9d3ee"
REQUEST = {
    "task": "Compare sales",
    "context": ["Annual values"],
    "outputs": [
        {
            "name": "answer",
            "type": "json",
            "schema": {
                "type": "object",
                "properties": {"rows": {"type": "integer", "description": "Row count"}},
                "required": ["rows"],
                "additionalProperties": False,
            },
        }
    ],
    "parameters": {"period": {"start": "2024-01-01", "end": "2024-12-31"}},
}


def saved_response():
    return {
        "response_id": "rsp_" + "1" * 64,
        "request_id": REQUEST_ID,
        "thread_id": THREAD,
        "primary_execution_id": "new",
        "study_id": "study-one",
        "version": 1,
        "published_at_ms": 1,
        "sources": [{"execution_id": "new", "native_request_id": REQUEST_ID,
                     "output_version": 1, "output_sha256": "a" * 64}],
        "content": {
            "declarations": REQUEST["outputs"],
            "outputs": [
                {"name": "answer", "type": "json", "value": {"rows": 2}},
            ],
        },
    }


@pytest.mark.parametrize("legacy", ["old_server", "normalized", "null"])
def test_historical_answer_remains_readable_without_reintroducing_a_plan_option(monkeypatch,legacy):
    import sys

    ordinary = saved_response
    reference = {"plan_id": "rpl_" + "a" * 64, "version": 1}

    def planned():
        value = ordinary()
        if legacy=="normalized": value["reuse_limitation"]="retired_response_plan"
        else: value["response_plan"] = reference if legacy=="old_server" else None
        return value

    monkeypatch.setattr(sys.modules[__name__], "saved_response", planned)

    async def scenario():
        async with clients() as (sdk, _, _, _):
            result = await sdk.research(RunRequest.model_validate(REQUEST))
            assert isinstance(result, ResearchCompleted)
            assert "response_plan" not in result.response.to_wire()
            assert "response_plan" not in result.response.reference().to_wire()
            if legacy=="null":
                assert result.reusable_study is not None
            else:
                assert result.reusable_study is None
                assert result.response.reference().reuse_limitation=="retired_response_plan"
                from stratifyx import DatePeriodConfig
                with pytest.raises(EpochError,match="no completed prepared study"):
                    await sdk.execute_saved(REQUEST_ID,period=DatePeriodConfig(start="2025-01-01"))

    asyncio.run(scenario())


@asynccontextmanager
async def clients(
    *,
    interrupt=False,
    missing_response=False,
    terminal_failure=False,
    no_execution=False,
    publication_error=None,
):
    def answer():
        value = saved_response()
        if no_execution:
            value["sources"] = []
            value.pop("primary_execution_id")
            value.pop("study_id")
        return value

    records = {}
    graph_calls = []
    backend_calls = []
    waits = 0

    def backend(request):
        backend_calls.append(request)
        path = request.url.path
        assert request.headers["Authorization"] == "Bearer fixture"
        if path == "/api/v1/integration/requests" and request.method == "POST":
            admission = json.loads(request.content)
            accepted = admission["request"]
            records.update(
                {"interaction": "interactive",
                    "request_id": REQUEST_ID,
                    "version": 0,
                    "created_at_ms": 1,
                    "updated_at_ms": 1,
                    "phase": "accepted",
                    "request": accepted,
                    "operation_id": admission["operation_id"],
                    "launch": admission["launch"],
                }
            )
            return httpx.Response(200, json=copy.deepcopy(records))
        if path.startswith("/api/v1/integration/requests/"):
            if request.method == "PATCH":
                body = json.loads(request.content)
                assert body.pop("expected_version") == records["version"]
                failure_intent = body.pop("failure_graph_run_id", None)
                if failure_intent is not None:
                    assert failure_intent == records["graph_run_id"]
                records.update(body)
                records["version"] += 1
                if "runtime" in body:
                    records["phase"] = "active"
                if "response_version" in body:
                    records["phase"] = "outputs_recorded"
                if "error" in body:
                    records["phase"] = "failed"
            else:
                assert request.method == "GET"
            return httpx.Response(200, json=copy.deepcopy(records))
        if path.startswith("/api/v1/integration/answers/" + saved_response()["response_id"]):
            if missing_response:
                return httpx.Response(
                    404,
                    json={
                        "error": "DataNotFound",
                        "message": "No response",
                        "timestamp": "2026-10-18T00:00:00Z",
                    },
                )
            assert path.endswith("/versions/1")
            return httpx.Response(200, json=answer())
        if path == "/api/v1/studies/executions/new":
            return httpx.Response(
                200, json=job("new", status="failed" if terminal_failure else "completed")
            )
        if path == "/api/v1/studies/executions/new/study":
            return httpx.Response(200, json={"execution_id": "new", "definition_id": "study-one", "captured_at": 1,
                "study": {"name": "Retained source", "description": "Transport fixture", "source": "fixture()",
                          "data": {"assets": []}, "authoring_origin": "agent"}})
        raise AssertionError(f"Unexpected native call: {request.method} {path}")

    run_state = None

    def settle_graph():
        nonlocal waits, run_state
        waits += 1
        reference = {key: value for key, value in answer().items()
                     if key not in {"content", "published_at_ms", "sources", "response_plan"}}
        result = {"authority_turn_id": "user-turn:" + REQUEST_ID,
                  "execution_ids": ["new"], "published_response": reference}
        if terminal_failure:
            result.pop("published_response")
            result["next_action_outcomes"] = {"failed": {
                "tool_call_id": "failed-call", "tool_name": "run_study", "subject": "sales",
                "status": "failed", "detail": "The selected execution failed.", "execution_id": "new",
            }}
        elif publication_error is not None:
            result.pop("published_response")
            result["publication_error"] = publication_error
        elif interrupt and waits == 1:
            result.pop("published_response")
        elif not missing_response:
            # The publisher settles the durable record as part of the accepted graph work.
            records.update(phase="outputs_recorded", response_id=answer()["response_id"], response_version=1)
            if not no_execution:
                records["current_execution_id"] = "new"
            records["version"] += 1
        run_state = result
        return result

    def graph(request):
        graph_calls.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/threads":
            return httpx.Response(200, json={"thread_id": THREAD})
        if request.method == "GET" and path == f"/threads/{THREAD}/state":
            return httpx.Response(200, json={"values": {}, "interrupts": [], "next": []})
        if request.method == "POST" and path == f"/threads/{THREAD}/runs":
            body = json.loads(request.content)
            assert body["input"]["sdk_request_id"] == REQUEST_ID
            records.update(graph_run_id=RUN, version=records["version"] + 1)
            settle_graph()
            return httpx.Response(200, json={"run_id": RUN, "metadata": body["metadata"]})
        if request.method == "POST" and path == f"/threads/{THREAD}/history":
            assert run_state is not None
            return httpx.Response(200, json=[{"values": run_state, "next": [],
                "interrupts": [INTERRUPT] if interrupt and waits == 1 else []}])
        if request.method == "GET" and path == f"/threads/{THREAD}/runs/{RUN}":
            return httpx.Response(200, json={"run_id": RUN, "status": "success",
                "metadata": {"epoch_sdk_request_id": REQUEST_ID}})
        if request.method == "GET" and path == f"/threads/{THREAD}/runs/{RUN}/join":
            return httpx.Response(200, json={})
        if request.method == "POST" and path == f"/threads/{THREAD}/runs/wait":
            body = json.loads(request.content)
            assert "input" not in body and "resume" in body["command"]
            return httpx.Response(200, json=settle_graph(),
                headers={"Content-Location": f"/threads/{THREAD}/runs/{RUN}"})
        raise AssertionError(f"Unexpected graph call: {request.method} {path}")

    async with (
        httpx.AsyncClient(
            base_url="https://graph.invalid", transport=httpx.MockTransport(graph)
        ) as graph_http,
        httpx.AsyncClient(transport=httpx.MockTransport(backend)) as backend_http,
    ):
        supervisor = supervisor_with_research(
            LangGraphClient(graph_http),
            AsyncStratifyX(
                base_url="https://backend.invalid", token="fixture", httpx_client=backend_http
            ),
        )
        yield EpochClient(supervisor), records, graph_calls, backend_calls


def test_research_admits_the_full_contract_and_returns_a_pinned_response():
    async def scenario():
        async with clients() as (sdk, records, _, _):
            result = await sdk.research(RunRequest.model_validate(REQUEST))
            assert isinstance(result, ResearchCompleted)
            assert result.to_wire()["status"] == "succeeded"
            assert result.response.to_wire() == saved_response()
            assert result.request_id == REQUEST_ID
            assert records["request"] == REQUEST
            assert records["current_execution_id"] == "new" and records["response_version"] == 1

    asyncio.run(scenario())


def test_a_fresh_client_reads_completion_without_any_graph_request():
    async def scenario():
        async with clients() as (sdk, _, graph_calls, backend_calls):
            first = await sdk.research(RunRequest.model_validate(REQUEST))
            graph_calls.clear()
            backend_calls.clear()
            fresh = EpochClient(sdk.supervisor)
            read = await fresh.research_status(REQUEST_ID)
            assert first == read and graph_calls == []
            assert all(call.method == "GET" for call in backend_calls)
            assert any(call.url.path.endswith("/versions/1") for call in backend_calls)

    asyncio.run(scenario())


def test_research_clarification_resumes_the_same_accepted_request_and_thread():
    async def scenario():
        async with clients(interrupt=True) as (sdk, records, graph_calls, _):
            waiting = await sdk.research(RunRequest.model_validate(REQUEST))
            assert isinstance(waiting, NeedsInput) and records["phase"] == "needs_input"
            fresh = EpochClient(sdk.supervisor)
            result = await fresh.resume_research(
                waiting,
                {
                    "interrupt-one": Answers(
                        answers=[
                            Answer(question_index=0, selected_indices=[0]),
                        ]
                    )
                },
            )
            assert isinstance(result, ResearchCompleted)
            assert result.request_id == waiting.handle.request_id == REQUEST_ID
            assert len([call for call in graph_calls if call.url.path == "/threads"]) == 1
            assert not any(call.method == "DELETE" for call in graph_calls)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "option,code",
    [
        ("missing_response", "OUTPUT_VALIDATION_FAILED"),
        ("terminal_failure", "EXECUTION_FAILED"),
    ],
)
def test_engine_completion_alone_cannot_certify_response_success(option, code):
    async def scenario():
        async with clients(**{option: True}) as (sdk, records, graph_calls, _):
            with pytest.raises(ResearchError) as error:
                await sdk.research(RunRequest.model_validate(REQUEST))
            assert error.value.request_id == REQUEST_ID
            assert error.value.execution_id == "new" and error.value.error.code == code
            assert records["phase"] == "failed" and "response_version" not in records
            graph_calls.clear()
            with pytest.raises(ResearchError) as reopened:
                await EpochClient(sdk.supervisor).research_status(REQUEST_ID)
            assert reopened.value.response == error.value.response
            assert graph_calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["sdk", "mcp"])
def test_publication_service_failure_keeps_its_code_in_fresh_request_reads(mode):
    failure = {
        "code": "TEMPORARILY_UNAVAILABLE",
        "message": "Epoch could not confirm the saved answer.",
        "retryable": False,
    }

    async def scenario():
        async with clients(publication_error=failure) as (sdk, records, graph_calls, _):
            with pytest.raises(ResearchError) as raised:
                await sdk.research(RunRequest.model_validate(REQUEST))
            assert raised.value.error.to_wire() == failure
            if mode == "mcp":
                async with Client(create_server(sdk.supervisor)) as mcp:
                    result = await mcp.call_tool(
                        "epoch_status", {"operation_id": "legacy-research"}
                    )
                    assert result.structured_content["error"] == failure
                    assert result.structured_content["request_id"] == REQUEST_ID
            assert records["phase"] == "failed"
            assert records["error"]["error"] == failure
            assert "response_version" not in records
            graph_calls.clear()
            with pytest.raises(ResearchError) as reopened:
                await EpochClient(sdk.supervisor).research_status(REQUEST_ID)
            assert reopened.value.error.to_wire() == failure
            assert graph_calls == []

    asyncio.run(scenario())


def test_prepared_work_is_explicitly_separate_from_research():
    async def scenario():
        async with clients() as (sdk, _, graph_calls, backend_calls):
            request = RunRequest.model_validate({**REQUEST, "study_id": "study-one"})
            with pytest.raises(ValueError, match="separate"):
                await sdk.research(request)
            assert not graph_calls and not backend_calls

    asyncio.run(scenario())


def test_mcp_research_uses_the_same_completion_and_fresh_status_path():
    from test_session import StreamService

    async def scenario():
        service = StreamService()
        async with service.client() as sdk, Client(create_server(sdk)) as mcp:
            result = await mcp.call_tool("epoch_run", {**REQUEST, "operation_id": "saved-research"})
            assert not result.is_error and result.structured_content["status"] == "succeeded"
            assert result.structured_content["response"]["content"] == saved_response()["content"]
            service.graph_calls.clear()
            fresh = await mcp.call_tool("epoch_status", {"operation_id": "saved-research"})
            assert not fresh.is_error and fresh.structured_content == result.structured_content
            assert service.graph_calls == []

    asyncio.run(scenario())


def test_sdk_can_complete_a_published_answer_without_starting_an_execution():
    async def scenario():
        request = {key: value for key, value in REQUEST.items() if key != "parameters"}
        async with clients(no_execution=True) as (sdk, records, _, calls):
            result = await sdk.research(RunRequest.model_validate(request))
            assert isinstance(result, ResearchCompleted)
            assert result.reusable_study is None
            assert result.response.primary_execution_id is None
            assert records["response_id"] == result.response.response_id
            assert not any("/studies/executions/" in call.url.path for call in calls)

    asyncio.run(scenario())


def test_published_report_reopens_with_the_original_study_and_report_receipt():
    async def scenario():
        async with clients() as (sdk, records, graph_calls, _):
            await sdk.research(RunRequest.model_validate(REQUEST))
            report = "req_" + "2" * 32
            records.update(source_execution_id="new", native_execution_request_id=report)
            graph_calls.clear()
            result = await sdk.research_status(REQUEST_ID)
            assert isinstance(result, ResearchCompleted)
            assert result.reusable_study is not None
            assert result.reusable_study.source_execution_id == "new"
            assert result.reusable_study.report_template is not None
            assert result.reusable_study.report_template.request_id == report
            assert graph_calls == []

    asyncio.run(scenario())

@pytest.mark.parametrize(
    "asked,saved,returned,valid",
    [
        (True, None, False, False),
        (False, None, True, False),
        (None, None, False, True),
        (True, None, True, True),
    ],
)
def test_reopened_answer_keeps_explicit_caller_nullability(monkeypatch, asked, saved, returned, valid):
    import sys

    def column(nullable):
        return {"name": "value", "type": "float64", **(
            {"nullable": nullable} if nullable is not None else {})}

    def declaration(nullable):
        return {"name": "measurements", "type": "table", "schema": [column(nullable)]}

    accepted = copy.deepcopy(REQUEST)
    accepted["outputs"] = [declaration(asked)]
    base_answer = saved_response

    def answer_with_columns():
        result = base_answer()
        result["content"] = {
            "declarations": [declaration(saved)],
            "outputs": [{**declaration(returned), "rows": [[5]]}],
        }
        return result

    monkeypatch.setattr(sys.modules[__name__], "saved_response", answer_with_columns)

    async def scenario():
        async with clients(no_execution=True) as (sdk, _, _, _):
            if valid:
                result = await sdk.research(RunRequest.model_validate(accepted))
                assert isinstance(result, ResearchCompleted)
                reopened = await sdk.research_status(REQUEST_ID)
                assert reopened == result
            else:
                with pytest.raises(EpochError) as error:
                    await sdk.research(RunRequest.model_validate(accepted))
                assert error.value.error.code == "OUTPUT_VALIDATION_FAILED"

    asyncio.run(scenario())
