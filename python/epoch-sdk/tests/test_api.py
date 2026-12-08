"""The v1 API client (ENG-2520): one URL and one API key, methods one-to-one with the contract."""

import hashlib
import json

import httpx
import pytest

from epoch_sdk import Epoch, EpochApiError, EpochError
from epoch_sdk import api as api_module

KEY = "epk_test_0123456789abcdef_" + "a" * 64
RESEARCH = {
    "id": "req_1",
    "object": "research",
    "status": "queued",
    "operation_id": "op-1",
    "thread_id": None,
    "created_at": "2026-11-11T10:00:00Z",
    "updated_at": "2026-11-11T10:00:00Z",
    "questions": [],
    "result": None,
    "error": None,
    "links": {"self": "/v1/research/req_1", "events": "/v1/research/req_1/events"},
}
OUTPUT = {"name": "summary", "type": "text", "format": "markdown", "instructions": "Explain it."}


def client(handler, **kwargs) -> Epoch:
    return Epoch(
        KEY,
        api_url="https://api.test.epoch.trade",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        **kwargs,
    )


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(api_module.time, "sleep", slept.append)
    return slept


def test_the_key_and_url_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("EPOCH_API_KEY", KEY)
    monkeypatch.setenv("EPOCH_API_URL", "https://api.dev.epoch.trade/")
    epoch = Epoch()
    assert epoch.api_url == "https://api.dev.epoch.trade"
    assert KEY not in repr(epoch)


def test_a_key_is_required(monkeypatch, tmp_path):
    monkeypatch.delenv("EPOCH_API_KEY", raising=False)
    # Without a key the client looks for a browser sign-in; keep that lookup off the real home.
    monkeypatch.setenv("EPOCH_CREDENTIAL_STORE", "file")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    with pytest.raises(ValueError, match="EPOCH_API_KEY"):
        Epoch()


def test_starting_research_sends_the_request_with_an_idempotency_key():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(202, json=RESEARCH)

    research = client(handler).research.create(
        "Compare MSFT and SPY volatility in 2025.",
        context=["Use daily returns in USD."],
        outputs=[OUTPUT],
    )
    assert research.id == "req_1" and research.status == "queued"
    assert research.links.self_ == "/v1/research/req_1"
    [request] = seen
    assert request.url == "https://api.test.epoch.trade/v1/research"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert request.headers["Idempotency-Key"]
    assert json.loads(request.content) == {
        "request": {
            "task": "Compare MSFT and SPY volatility in 2025.",
            "context": ["Use daily returns in USD."],
            "outputs": [OUTPUT],
        }
    }


def test_an_invalid_request_fails_before_any_call():
    with pytest.raises(ValueError):
        client(lambda r: httpx.Response(202, json=RESEARCH)).research.create("Task", outputs=[])


def test_an_outage_is_retried_with_the_same_idempotency_key(no_sleep):
    keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers["Idempotency-Key"])
        if len(keys) == 1:
            return httpx.Response(
                503,
                headers={"Retry-After": "2"},
                json={
                    "title": "Service unavailable",
                    "status": 503,
                    "code": "TEMPORARILY_UNAVAILABLE",
                    "retryable": True,
                },
            )
        return httpx.Response(202, json=RESEARCH)

    client(handler).research.create("Task", outputs=[OUTPUT], idempotency_key="mine")
    assert keys == ["mine", "mine"]
    assert no_sleep == [2.0]


def test_a_problem_raises_an_epoch_error_with_its_details():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "type": "about:blank",
                "title": "Conflict",
                "status": 409,
                "code": "IDEMPOTENCY_CONFLICT",
                "retryable": False,
                "detail": "This operation ID already has different accepted inputs.",
                "request_id": "r-9",
            },
        )

    with pytest.raises(EpochApiError) as failure:
        client(handler).research.create("Task", outputs=[OUTPUT])
    error = failure.value
    assert isinstance(error, EpochError)
    assert (error.status, error.request_id, error.error.code) == (
        409,
        "r-9",
        "IDEMPOTENCY_CONFLICT",
    )
    assert "different accepted inputs" in str(error)


def test_wait_reads_until_research_finishes_or_asks(no_sleep):
    states = iter(["queued", "running", "needs_input"])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**RESEARCH, "status": next(states)})

    research = client(handler).research.wait("req_1", poll_interval=5)
    assert research.status == "needs_input"
    assert no_sleep == [5, 5]


def test_wait_keeps_reading_through_a_passing_outage():
    busy = {"title": "Busy", "status": 503, "code": "TEMPORARILY_UNAVAILABLE", "retryable": True}
    replies = iter(
        [
            httpx.Response(503, json=busy),
            httpx.Response(503, json=busy),
            httpx.Response(200, json={**RESEARCH, "status": "completed"}),
        ]
    )
    epoch = client(lambda request: next(replies), max_retries=0)
    assert epoch.research.wait("req_1", poll_interval=1).status == "completed"


def sse(*frames: str) -> bytes:
    return "".join(frames).encode()


def test_events_resume_after_the_last_event_and_stop_at_the_answer():
    calls: list[str | None] = []
    completed = {"event": "completed", "research": {**RESEARCH, "status": "completed"}}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers.get("Last-Event-ID"))
        if len(calls) == 1:  # The connection drops after one event.
            body = sse(
                'data: {"event": "status", "research_id": "req_1", "status": "running"}\n\n',
                ": keep-alive\n\n",
                'id: 1-0\ndata: {"event": "ui", "research_id": "req_1", "message": {}}\n\n',
            )
        else:
            body = sse(f"id: 2-0\ndata: {json.dumps(completed)}\n\n")
        return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})

    events = list(client(handler).research.events("req_1"))
    assert [e["event"] for e in events] == ["status", "ui", "completed"]
    assert calls == [None, "1-0"]


def test_answers_are_sent_by_question_id():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/research/req_1/answers"
        assert json.loads(request.content) == {
            "answers": {"q-1": {"answers": [{"question_index": 0, "selected_indices": [0]}]}}
        }
        return httpx.Response(202, json={**RESEARCH, "status": "running"})

    assert (
        client(handler)
        .research.answer(
            "req_1", {"q-1": {"answers": [{"question_index": 0, "selected_indices": [0]}]}}
        )
        .status
        == "running"
    )


def test_rows_reads_every_page_of_the_same_version():
    asked: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        offset = int(request.url.params["offset"])
        return httpx.Response(
            200,
            json={
                "response_id": "rsp_1",
                "version": 3,
                "name": "volatility",
                "type": "table",
                "schema": [{"name": "symbol", "type": "string"}],
                "rows": [[f"S{offset}"]],
                "offset": offset,
                "total_rows": 2,
                "next_offset": 1 if offset == 0 else None,
            },
        )

    rows = client(handler).responses.rows("rsp_1", "volatility")
    assert rows == [["S0"], ["S1"]]
    assert asked == [
        {"offset": "0", "page_size": "1000"},
        {"version": "3", "offset": "1", "page_size": "1000"},
    ]


def test_a_run_needs_exactly_one_source_and_sends_its_dates():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {
            "research_id": "req_1",
            "parameters": {"period": {"start": "2026-01-01", "end": "2026-10-31"}},
        }
        return httpx.Response(
            202,
            json={
                "id": "job_1",
                "status": "running",
                "study_id": "std_1",
                "created_at": "2026-11-11T10:00:00Z",
                "progress": {"phase": "simulating", "percent": 42.0},
                "links": {"self": "/v1/executions/job_1"},
            },
        )

    epoch = client(handler)
    assert (
        epoch.executions.create("req_1", start="2026-01-01", end="2026-10-31").progress.percent
        == 42.0
    )  # type: ignore[union-attr]
    with pytest.raises(ValueError):
        epoch.executions.create()


def test_research_reads_its_request_and_its_links():
    request = {"task": "Compare MSFT and SPY volatility in 2025.", "outputs": [OUTPUT]}
    links = {
        **RESEARCH["links"],
        "app": "https://app.epoch.trade/api-playground/research/req_1",
        "conversation": "https://app.epoch.trade/markets?thread=thread-1",
    }
    reply = {**RESEARCH, "request": request, "links": links}
    research = client(lambda _: httpx.Response(200, json=reply)).research.get("req_1")
    assert research.request is not None and research.request.to_wire() == request
    assert research.links.app == links["app"]
    assert research.links.conversation == links["conversation"]


def test_a_pending_question_reads_its_round_and_option_details():
    question = {
        "id": "int-2",
        "kind": "ask_user",
        "title": "Feature history",
        "briefing": "History and lookbacks are separate settings.",
        "questions": [
            {
                "question": "Which history should the features cover?",
                "description": "Longer history gives more training rows.",
                "options": [
                    {"label": "Five years", "recommended": True, "description": "1,250 days."},
                    {"label": "One year", "recommended": False, "description": None},
                ],
                "multi_select": False,
            }
        ],
    }
    reply = {**RESEARCH, "status": "needs_input", "questions": [question]}
    [pending] = client(lambda _: httpx.Response(200, json=reply)).research.get("req_1").questions
    assert (pending.title, pending.briefing) == (question["title"], question["briefing"])
    assert [o.description for o in pending.questions[0].options] == ["1,250 days.", None]


def test_a_request_or_period_this_client_cannot_read_is_left_out():
    # A newer server can send shapes an older client doesn't know; the rest of the reply still reads.
    reply = {**RESEARCH, "request": {"task": "Ask.", "outputs": [OUTPUT], "newer": True}}
    assert client(lambda _: httpx.Response(200, json=reply)).research.get("req_1").request is None
    assert api_module.Research.model_validate(RESEARCH).request is None
    run = {
        "id": "job_1",
        "status": "running",
        "study_id": "std_1",
        "created_at": "2026-11-11T10:00:00Z",
        "links": {"self": "/v1/executions/job_1"},
    }
    assert api_module.Execution.model_validate({**run, "period": {"start": "soon"}}).period is None
    period = api_module.Execution.model_validate(
        {**run, "period": {"start": "2026-01-01", "end": "2026-11-15"}}
    ).period
    assert period is not None and (str(period.start), str(period.end)) == (
        "2026-01-01",
        "2026-11-15",
    )


def test_suggested_parts_arrive_as_output_requests_and_unreadable_ones_are_left_out():
    sent: list[dict] = []
    table = {"name": "features", "type": "table", "schema": [{"name": "date", "type": "date"}]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/outputs/suggestions"
        sent.append(json.loads(request.content))
        newer = {"name": "chart", "type": "chart", "kind": "line"}
        return httpx.Response(200, json={"outputs": [OUTPUT, table, newer]})

    suggested = client(handler).outputs.suggest(
        "Build ML features.", context=["Daily."], outputs=[OUTPUT], part=None
    )
    assert [o.name for o in suggested] == ["summary", "features"]
    assert sent == [{"task": "Build ML features.", "context": ["Daily."], "outputs": [OUTPUT]}]
    client(handler).outputs.suggest("Build ML features.", part={"type": "table", "name": "features"})
    assert sent[-1]["part"] == {"type": "table", "name": "features"}


def test_upload_sends_the_exact_bytes_and_their_digest(tmp_path):
    path = tmp_path / "q3-sales.csv"
    path.write_bytes(b"date,revenue\n2026-07-01,1\n")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Content-Type"] == "application/octet-stream"
        assert request.url.params["name"] == "q3-sales.csv"
        assert request.url.params["media_type"] == "text/csv"
        assert request.url.params["content_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert request.content == path.read_bytes()
        return httpx.Response(200, json={"file_ref": "file_1", "name": "q3-sales.csv"})

    assert client(handler).files.upload(path)["file_ref"] == "file_1"


def problem(status: int, code: str, *, retryable: bool, title: str = "Problem") -> dict:
    return {"title": title, "status": status, "code": code, "retryable": retryable}


def test_a_table_page_as_the_server_sends_it_parses():
    # The v1 server leaves out a column's absent description and unit; null would be refused.
    page = {
        "response_id": "rsp_1", "version": 1, "name": "results", "type": "table",
        "schema": [{"name": "ticker", "type": "string", "nullable": False},
                   {"name": "volatility", "type": "float64", "nullable": True, "unit": "percent"}],
        "rows": [["MSFT", 21.4], ["SPY", None]], "offset": 0, "total_rows": 2, "next_offset": None,
    }
    epoch = client(lambda request: httpx.Response(200, json=page))
    assert epoch.responses.rows("rsp_1", "results") == [["MSFT", 21.4], ["SPY", None]]


def test_an_answer_is_sent_once_after_an_outage(no_sleep):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503, json=problem(503, "TEMPORARILY_UNAVAILABLE", retryable=True))

    with pytest.raises(EpochApiError):
        client(handler).research.answer("req_1", {"q-1": {"answers": []}})
    assert len(calls) == 1 and "Idempotency-Key" not in calls[0].headers


def test_an_answer_is_sent_once_after_a_lost_connection():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ReadError("reset", request=request)

    with pytest.raises(httpx.ReadError):
        client(handler).datasets.save("drf_1", name="Sales")
    assert len(calls) == 1


def test_an_answer_refused_by_a_rate_limit_is_sent_again(no_sleep):
    replies = iter([
        httpx.Response(429, json=problem(429, "RATE_LIMITED", retryable=True), headers={"Retry-After": "-5"}),
        httpx.Response(202, json={**RESEARCH, "status": "running"}),
    ])
    epoch = client(lambda request: next(replies))
    assert epoch.research.answer("req_1", {"q-1": {"answers": []}}).status == "running"
    assert no_sleep == [0.0]  # A negative Retry-After waits no time.


def test_retries_follow_the_servers_retryable_flag(no_sleep):
    replies = iter([
        httpx.Response(500, json=problem(500, "INTERNAL_ERROR", retryable=True)),
        httpx.Response(200, json=RESEARCH),
    ])
    assert client(lambda request: next(replies)).research.get("req_1").id == "req_1"
    lasting = client(lambda request: httpx.Response(
        503, json=problem(503, "TEMPORARILY_UNAVAILABLE", retryable=False)))
    with pytest.raises(EpochApiError):
        lasting.research.get("req_1")


def test_an_api_error_keeps_the_servers_code():
    reply = {**problem(422, "DATA_REQUIRED", retryable=False, title=""), "detail": "Upload the sales file."}
    with pytest.raises(EpochApiError) as failure:
        client(lambda request: httpx.Response(422, json=reply)).research.get("req_1")
    error = failure.value
    assert (error.code, error.error.code, error.retryable) == ("DATA_REQUIRED", "DATA_REQUIRED", False)
    assert str(error) == "Upload the sales file."


def test_wait_reads_once_more_at_its_deadline(monkeypatch):
    now = [0.0]
    reads: list[float] = []
    monkeypatch.setattr(api_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(api_module.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))

    def handler(request: httpx.Request) -> httpx.Response:
        reads.append(now[0])
        return httpx.Response(200, json={**RESEARCH, "status": "running"})

    with pytest.raises(TimeoutError, match="still running"):
        client(handler).research.wait("req_1", poll_interval=5, timeout=12)
    assert reads == [0.0, 5.0, 10.0, 12.0]


def test_events_reconnect_after_a_brief_outage(no_sleep):
    calls: list[str | None] = []
    completed = {"event": "completed", "research": {**RESEARCH, "status": "completed"}}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers.get("Last-Event-ID"))
        if len(calls) == 1:
            return httpx.Response(503, json=problem(503, "TEMPORARILY_UNAVAILABLE", retryable=True),
                                  headers={"Retry-After": "2"})
        return httpx.Response(200, content=sse(f"id: 2-0\ndata: {json.dumps(completed)}\n\n"),
                              headers={"Content-Type": "text/event-stream"})

    events = list(client(handler).research.events("req_1", last_event_id="1-0"))
    assert [e["event"] for e in events] == ["completed"]
    assert calls == ["1-0", "1-0"] and no_sleep == [2.0]


def test_events_stop_at_a_lasting_refusal():
    epoch = client(lambda request: httpx.Response(404, json=problem(404, "NOT_FOUND", retryable=False)))
    with pytest.raises(EpochApiError) as failure:
        list(epoch.research.events("req_other"))
    assert failure.value.code == "NOT_FOUND"


@pytest.mark.parametrize("operation", ["create", "wait", "execution_wait", "events"])
def test_a_weekly_limit_is_specific_terminal_and_never_retried(operation, no_sleep):
    from epoch_sdk import UsageLimitReached
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(403, headers={"Retry-After": "900"}, json={
            "title": "Weekly limit reached", "status": 403, "code": "USAGE_LIMIT_REACHED",
            # Even an incorrect upstream retry flag cannot create a quota wait loop.
            "retryable": True, "meter": "assistant", "resets_at": "2026-11-23T00:00:00Z",
        })
    epoch = client(handler)
    with pytest.raises(UsageLimitReached) as raised:
        if operation == "create": epoch.research.create("Task", outputs=[OUTPUT])
        elif operation == "wait": epoch.research.wait("req_1")
        elif operation == "execution_wait": epoch.executions.wait("job_1")
        else: list(epoch.research.events("req_1"))
    error = raised.value
    assert isinstance(error, EpochApiError) and not error.retryable and error.retry_after is None
    assert error.meter == "assistant" and error.resets_at == "2026-11-23T00:00:00Z"
    assert "Mon 23 Nov, 00:00 UTC" in str(error)
    assert error.error.to_wire()["resets_at"] == error.resets_at
    assert len(seen) == 1 and no_sleep == []


def test_new_answer_readers_opt_in_to_skipped_text_metadata():
    seen = []
    epoch = client(lambda r: (seen.append(r), httpx.Response(200, json={}))[1])
    epoch.request("GET", "/v1/responses/rsp_1")
    assert seen[0].headers["Epoch-Features"] == "ai-text-skipped-v1"


def test_public_client_reads_the_published_revision_and_sealed_sources():
    from test_responses import example

    answer = example()
    answer["response_id"] = "rsp_" + "a" * 64
    answer["sources"] = [{
        "execution_id": answer["primary_execution_id"], "native_request_id": "req_" + "b" * 32,
        "output_version": 3, "output_sha256": "c" * 64,
    }]
    answer["research_request_id"] = "req_" + "d" * 32

    def handler(request):
        assert request.url.params["version"] == str(answer["version"])
        return httpx.Response(200, json=answer)

    saved = client(handler).responses.get(answer["response_id"], version=answer["version"])
    assert saved.to_wire() == answer


def test_public_client_submits_typed_execution_attachments_and_reads_dashboard_links():
    from epoch_sdk.research_operations import ExecutionAttachment

    def handler(request):
        assert json.loads(request.content)["execution_attachments"] == [{"execution_id": "execution-1"}]
        return httpx.Response(202, json={
            **RESEARCH, "links": {**RESEARCH["links"], "dashboards": ["https://app.epoch.trade/studies/study-1"]},
        })

    research = client(handler).research.create("Report on these results", outputs=[OUTPUT],
        execution_attachments=[ExecutionAttachment(execution_id="execution-1")])
    assert research.links.dashboards == ["https://app.epoch.trade/studies/study-1"]


def test_one_shot_problem_preserves_corrected_request_guidance():
    problem = api_module.Problem.model_validate({
        'title': 'More context is required', 'status': 422, 'code': 'CLARIFICATION_REQUIRED', 'retryable': False,
        'gaps': [{'description': 'Company and period', 'field': 'task'}],
        'questions': [{'question': 'Which company and period?'}],
        'recommended_task': 'Analyze Acme revenue in 2025',
    })
    error = EpochApiError(problem)
    assert error.problem.gaps[0].field == 'task'
    assert error.error.questions[0].question == 'Which company and period?'
    assert error.error.recommended_task == 'Analyze Acme revenue in 2025'
    assert not error.retryable


def test_conversation_key_is_sent_and_cannot_be_combined_with_thread_id():
    seen = []
    def handler(request):
        seen.append(json.loads(request.content)); return httpx.Response(202, json=RESEARCH)
    epoch = client(handler)
    epoch.research.create('Explain', outputs=[OUTPUT], conversation_key='notebook-one')
    assert seen[0]['conversation_key'] == 'notebook-one'
    with pytest.raises(ValueError, match='not both'):
        epoch.research.create('Explain', outputs=[OUTPUT], conversation_key='notebook-one', thread_id='thread')
    assert len(seen) == 1
