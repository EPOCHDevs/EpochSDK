"""Epoch's public v1 API with one URL and one API key (ENG-2520).

    from epoch_sdk import Epoch

    epoch = Epoch()  # Reads EPOCH_API_KEY (or uses your `epoch login`), and EPOCH_API_URL when set.
    research = epoch.research.create(
        task="Compare MSFT and SPY volatility in 2025.",
        outputs=[{"name": "summary", "type": "text", "instructions": "Explain it briefly."}],
    )
    research = epoch.research.wait(research.id)
    answer = epoch.responses.get(research.result.response.id)

Each method is one v1 operation (contracts/public-v1.openapi.json), plus `wait` and `rows`, which
repeat reads for you. Calls that start work send an Idempotency-Key, so a retried call attaches to
the work it already started instead of starting it twice. Calls the server does not deduplicate
(answering, saving a dataset) are never sent twice. Failures raise EpochApiError.

The direct clients (EpochClient over Backend and LangGraph) remain for Epoch's own apps.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import quote

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)

from .contracts import (
    AccessRequirement,
    DataRequirement,
    DomainError,
    Gap,
    OutputRequest,
    ResetTime,
    RunRequest,
    UsageMeter,
)
from .contracts import Question as ClarificationQuestion
from .errors import EpochError, usage_limit_message
from .native_parameters import NativePeriod
from .research_log import LogTarget, ResearchLog, research_log
from .research_operations import ExecutionAttachment
from .responses import ResearchAnswerRevision, ResponseTablePage

DEFAULT_API_URL = "https://api.epoch.trade"
RETRYABLE = frozenset({429, 502, 503, 504})
FINISHED = frozenset({"completed", "failed", "cancelled", "needs_input"})
FINAL_EVENTS = frozenset({"questions", "completed", "failed"})

type Status = Literal["queued", "running", "needs_input", "completed", "failed", "cancelled"]


class EpochApiError(EpochError):
    """A v1 problem response, with the API's own words and stable code."""

    def __init__(self, problem: Problem, *, retry_after: float | None = None) -> None:
        self.problem = problem
        self.status = problem.status
        self.code = problem.code
        self.retryable = problem.retryable
        self.request_id = problem.request_id
        # Seconds the server asked you to wait, when it said.
        self.retry_after = retry_after
        message = problem.detail or problem.title or f"HTTP {problem.status}"
        # The API's own code, including codes newer than this client: never remapped.
        super().__init__(DomainError.model_construct(
            code=problem.code, message=message, retryable=problem.retryable,
            meter=problem.meter, resets_at=problem.resets_at, gaps=problem.gaps,
            questions=problem.questions, recommended_task=problem.recommended_task,
            data_requirements=problem.data_requirements, access_requirements=problem.access_requirements,
        ))


class _Reply(BaseModel):
    # Replies may gain fields; older clients keep working.
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


def _or_none(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    # A field in a shape this client can't read is left out; the rest of the reply still reads.
    try:
        return handler(value)
    except ValidationError:
        return None


class Problem(_Reply):
    title: str
    status: int
    code: str
    retryable: bool = False
    detail: str | None = None
    request_id: str | None = None
    meter: UsageMeter | None = None
    resets_at: ResetTime | None = None
    gaps: list[Gap] | None = None
    questions: list[ClarificationQuestion] | None = None
    recommended_task: str | None = None
    data_requirements: list[DataRequirement] | None = None
    access_requirements: list[AccessRequirement] | None = None


class UsageLimitReached(EpochApiError):
    """A weekly allowance refusal. It is terminal, never a retryable rate limit."""

    def __init__(self, problem: Problem, *, retry_after: float | None = None) -> None:
        super().__init__(problem.model_copy(update={"retryable": False}), retry_after=None)
        self.meter = problem.meter
        self.resets_at = problem.resets_at
        self.args = (usage_limit_message(self.meter, self.resets_at),)


def _api_error(problem: Problem, *, retry_after: float | None = None) -> EpochApiError:
    if problem.status == 403 and problem.code == "USAGE_LIMIT_REACHED":
        return UsageLimitReached(problem)
    return EpochApiError(problem, retry_after=retry_after)


class ResponseRef(_Reply):
    id: str
    version: int


class Links(_Reply):
    self_: str = Field(alias="self")
    events: str | None = None
    app: str | None = Field(
        default=None,
        description="Opens the research in the Epoch API Playground: its log, its answer, and runs "
        "for other dates.",
    )
    conversation: str | None = Field(
        default=None,
        description="Opens the research's conversation in the Epoch Terminal, where questions the "
        "API cannot describe are answered.",
    )
    response: str | None = None
    dashboards: list[str] | None = None


class SavedStudy(BaseModel):
    """A study to run again. Pass it back unchanged to executions.create(study=...)."""

    model_config = ConfigDict(extra="allow")
    study_id: str
    source_execution_id: str
    thread_id: str | None = None


class ResearchResult(_Reply):
    response: ResponseRef
    reusable_study: SavedStudy | None = None
    source_execution_id: str | None = None


class Option(_Reply):
    label: str
    recommended: bool = False
    description: str | None = None


class Question(_Reply):
    question: str
    description: str = ""
    options: list[Option] = Field(default_factory=list[Option])
    multi_select: bool = False


class PendingQuestion(_Reply):
    """A question Epoch is waiting on: answer it by `id` with research.answer."""

    id: str
    kind: Literal["ask_user", "dataset_review"]
    title: str | None = None
    briefing: str | None = None
    questions: list[Question] = Field(default_factory=list[Question])
    review: dict[str, Any] | None = None


class Research(_Reply):
    id: str
    status: Status
    operation_id: str
    thread_id: str | None = None
    request: Annotated[RunRequest | None, WrapValidator(_or_none)] = Field(
        default=None,
        description="The request as it was accepted. Pass it to research.create to ask again.",
    )
    created_at: datetime
    updated_at: datetime
    questions: list[PendingQuestion] = Field(default_factory=list[PendingQuestion])
    result: ResearchResult | None = None
    error: Problem | None = None
    links: Links


class ExecutionProgress(_Reply):
    phase: str | None = None
    percent: float | None = None
    current: int | None = None
    total: int | None = None
    unit: str | None = None


class ExecutionAnswer(_Reply):
    """The declared answer. The run is running until it settles, so completed means delivered."""

    status: Status
    response: ResponseRef | None = None
    report_execution_id: str | None = None


class Execution(_Reply):
    id: str
    status: Status
    operation_id: str | None = None
    study_id: str
    parent_execution_id: str | None = None
    period: Annotated[NativePeriod | None, WrapValidator(_or_none)] = Field(
        default=None, description="The dates the run covers."
    )
    created_at: datetime
    progress: ExecutionProgress | None = None
    answer: ExecutionAnswer | None = None
    reusable_study: SavedStudy | None = None
    error: Problem | None = None
    links: Links


class _Resource:
    def __init__(self, client: Epoch) -> None:
        self._client = client


class ResearchApi(_Resource):
    def create(
        self,
        task: str | RunRequest,
        *,
        context: Sequence[str] = (),
        outputs: Sequence[OutputRequest | Mapping[str, Any]] = (),
        execution_attachments: Sequence[ExecutionAttachment] = (),
        thread_id: str | None = None,
        conversation_key: str | None = None,
        idempotency_key: str | None = None,
    ) -> Research:
        """Starts research and returns at once. Follow it with wait, events or get."""
        if isinstance(task, RunRequest):
            request = task.to_wire()
        else:
            request = RunRequest.model_validate(
                {
                    "task": task,
                    "context": list(context),
                    "outputs": [
                        o.to_wire() if isinstance(o, BaseModel) else dict(o) for o in outputs
                    ],  # type: ignore[union-attr]
                }
            ).to_wire()
        body: dict[str, Any] = {"request": request}
        if execution_attachments:
            body["execution_attachments"] = [source.to_wire() for source in execution_attachments]
        if thread_id is not None and conversation_key is not None:
            raise ValueError("Pass thread_id or conversation_key, not both")
        if thread_id is not None:
            body["thread_id"] = thread_id
        if conversation_key is not None:
            body["conversation_key"] = conversation_key
        reply = self._client.request(
            "POST", "/v1/research", json=body, idempotency_key=idempotency_key
        )
        return Research.model_validate(reply)

    def get(self, research_id: str) -> Research:
        """The research now. Reading never starts or resumes work."""
        return Research.model_validate(
            self._client.request("GET", f"/v1/research/{_path(research_id)}")
        )

    def answer(self, research_id: str, answers: Mapping[str, Any]) -> Research:
        """Answers every pending question by its id; the research continues from the same point.

        An ask_user answer is {"answers": [{"question_index": 0, "selected_indices": [0]}]}, with
        free_form_input for your own words. It is sent once: if the reply is lost, read the
        research to see whether it continued.
        """
        reply = self._client.request(
            "POST",
            f"/v1/research/{_path(research_id)}/answers",
            json={"answers": dict(answers)},
            deduplicated=False,
        )
        return Research.model_validate(reply)

    def wait(
        self,
        research_id: str,
        *,
        poll_interval: float = 10.0,
        timeout: float | None = None,
        log: LogTarget = None,
    ) -> Research:
        """Reads the research until it finishes, stops, or asks a question.

        In a terminal or a notebook it also prints the research's log as it goes: a line for each
        finished step, to stderr in a terminal and to the cell's output in a notebook. log=False
        turns it off, log=True prints it anywhere, and a file object receives it instead. While
        it logs, it follows the research's events rather than reading it every poll_interval.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        out = research_log(log)
        if out is None:
            return self._poll(research_id, poll_interval, deadline, None)
        with out:
            research = self._client.retrying(lambda: self.get(research_id))
            out.begin_research(research_id, link=research.links.app if research else None)
            if research is not None and research.status in FINISHED:
                out.research_settled(research.model_dump(mode="json", by_alias=True))
                return research
            try:
                for event in self._events(research_id, None, deadline):
                    out.research_event(event)
                    if event.get("event") in FINAL_EVENTS:
                        return Research.model_validate(event["research"])
            except EpochApiError as error:
                if not error.retryable:
                    raise
            # The event stream kept dropping: read the research instead, as without a log.
            return self._poll(research_id, poll_interval, deadline, out)

    def _poll(
        self,
        research_id: str,
        poll_interval: float,
        deadline: float | None,
        out: ResearchLog | None,
    ) -> Research:
        while True:
            research = self._client.retrying(lambda: self.get(research_id))
            if research is not None and out is not None:
                out.status(research.status)
            if research is not None and research.status in FINISHED:
                if out is not None:
                    out.research_settled(research.model_dump(mode="json", by_alias=True))
                return research
            state = research.status if research else "unread"
            time.sleep(_pause(poll_interval, deadline, f"Research {research_id} is still {state}"))

    def events(
        self, research_id: str, *, last_event_id: str | None = None
    ) -> Iterator[dict[str, Any]]:
        """Each event as it happens, until a question, the answer or a failure.

        A dropped, quiet or briefly unavailable stream reconnects after the last event received.
        Stopping early never cancels the research.
        """
        return self._events(research_id, last_event_id, None)

    def _events(
        self, research_id: str, last_event_id: str | None, deadline: float | None
    ) -> Iterator[dict[str, Any]]:
        last = last_event_id
        attempt = 0
        while True:
            wait: float | None = None
            try:
                for event_id, data in self._client.stream(
                    f"/v1/research/{_path(research_id)}/events",
                    last,
                    deadline=deadline,
                    waiting=f"Research {research_id} is still running",
                ):
                    attempt = 0
                    if event_id:
                        last = event_id
                    yield data
                    if data.get("event") in FINAL_EVENTS:
                        return
            except httpx.TransportError:
                pass
            except EpochApiError as error:
                if not error.retryable:
                    raise
                wait = error.retry_after
            attempt += 1
            if attempt > self._client.max_retries:
                raise EpochApiError(
                    Problem(
                        title="The event stream kept dropping",
                        status=503,
                        code="TEMPORARILY_UNAVAILABLE",
                        retryable=True,
                    )
                )
            time.sleep(wait if wait is not None else min(8.0, 0.5 * 2**attempt))


class ExecutionsApi(_Resource):
    def create(
        self,
        research_id: str | None = None,
        *,
        study: SavedStudy | Mapping[str, Any] | None = None,
        start: str | None = None,
        end: str | None = None,
        idempotency_key: str | None = None,
    ) -> Execution:
        """Runs a finished research's study again, for new dates. Pass research_id or study."""
        if (research_id is None) == (study is None):
            raise ValueError("Pass exactly one of research_id or study")
        period = {key: value for key, value in (("start", start), ("end", end)) if value}
        body: dict[str, Any] = {"parameters": {"period": period} if period else {}}
        if research_id is not None:
            body["research_id"] = research_id
        else:
            body["study"] = (
                study.model_dump(mode="json", exclude_none=True)
                if isinstance(study, BaseModel)
                else dict(study or {})
            )
        reply = self._client.request(
            "POST", "/v1/executions", json=body, idempotency_key=idempotency_key
        )
        return Execution.model_validate(reply)

    def get(self, execution_id: str) -> Execution:
        return Execution.model_validate(
            self._client.request("GET", f"/v1/executions/{_path(execution_id)}")
        )

    def wait(
        self,
        execution_id: str,
        *,
        poll_interval: float | None = None,
        timeout: float | None = None,
        log: LogTarget = None,
    ) -> Execution:
        """Reads the run until it finishes and its answer is saved, or it stops.

        Like research.wait, it prints the run's log in a terminal or a notebook; log=False turns
        it off. A run has no event stream, so the log comes from reading it: every 2 seconds
        while it logs and every 10 seconds otherwise, unless you set poll_interval.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        out = research_log(log)
        interval = poll_interval if poll_interval is not None else (2.0 if out else 10.0)
        if out is None:
            return self._poll(execution_id, interval, deadline, None)
        with out:
            return self._poll(execution_id, interval, deadline, out)

    def _poll(
        self,
        execution_id: str,
        poll_interval: float,
        deadline: float | None,
        out: ResearchLog | None,
    ) -> Execution:
        begun = False
        while True:
            execution = self._client.retrying(lambda: self.get(execution_id))
            if execution is not None and out is not None:
                if not begun:
                    out.begin_run(execution_id, link=execution.links.app)
                    begun = True
                out.run_read(execution.model_dump(mode="json"))
            writing = (
                execution is not None
                and execution.status == "completed"
                and execution.answer is not None
                and execution.answer.status in ("queued", "running")
            )
            if execution is not None and execution.status in FINISHED and not writing:
                return execution
            state = execution.status if execution else "unread"
            time.sleep(_pause(poll_interval, deadline, f"Run {execution_id} is still {state}"))


class _Suggested(_Reply):
    # A part in a shape this client can't read is left out, so the others still arrive.
    outputs: list[Annotated[OutputRequest | None, WrapValidator(_or_none)]] = Field(
        default_factory=list[OutputRequest | None]
    )


class OutputsApi(_Resource):
    def suggest(
        self,
        task: str,
        *,
        context: Sequence[str] = (),
        outputs: Sequence[OutputRequest | Mapping[str, Any]] = (),
        part: Mapping[str, str] | None = None,
    ) -> list[OutputRequest]:
        """Drafts what you get back for a question: written answers, tables and structured data.

        With part={"type": "table" | "json", "name": ...}, drafts that one part's columns or fields
        instead. One model call; nothing is started or saved. Review and edit what comes back
        before passing it to research.create(outputs=...). Parts in `outputs` are left out.
        """
        body: dict[str, Any] = {
            "task": task,
            "context": list(context),
            "outputs": [
                o.to_wire() if isinstance(o, BaseModel) else dict(o) for o in outputs
            ],  # type: ignore[union-attr]
        }
        if part is not None:
            body["part"] = dict(part)
        # Drafting starts nothing, so a retry after an outage is safe.
        reply = self._client.request("POST", "/v1/outputs/suggestions", json=body)
        return [o for o in _Suggested.model_validate(reply).outputs if o is not None]


class ResponsesApi(_Resource):
    def get(self, response_id: str, *, version: int | None = None) -> ResearchAnswerRevision:
        """A saved answer; the latest version unless you pin one."""
        reply = self._client.request(
            "GET", f"/v1/responses/{_path(response_id)}", params={"version": version}
        )
        return ResearchAnswerRevision.model_validate(reply)

    def table(
        self,
        response_id: str,
        name: str,
        *,
        version: int | None = None,
        offset: int = 0,
        page_size: int = 1000,
    ) -> ResponseTablePage:
        """One page of an answer's table. Follow next_offset, with the page's version."""
        reply = self._client.request(
            "GET",
            f"/v1/responses/{_path(response_id)}/tables/{_path(name)}",
            params={"version": version, "offset": offset, "page_size": page_size},
        )
        return ResponseTablePage.model_validate(reply)

    def rows(self, response_id: str, name: str, *, version: int | None = None) -> list[list[Any]]:
        """Every row of an answer's table, reading page after page of the same version."""
        rows: list[list[Any]] = []
        offset: int | None = 0
        while offset is not None:
            page = self.table(response_id, name, version=version, offset=offset)
            version = page.version
            rows.extend(page.rows)
            offset = page.next_offset
        return rows


class FilesApi(_Resource):
    def upload(
        self, file: str | Path | bytes, *, name: str | None = None, media_type: str | None = None
    ) -> dict[str, Any]:
        """Uploads one file. The same content uploaded again returns the same file."""
        if isinstance(file, bytes):
            if not name:
                raise ValueError("Name the file you upload from bytes")
            content = file
        else:
            path = Path(file)
            content = path.read_bytes()
            name = name or path.name
        params = {
            "name": name,
            "media_type": media_type or _media_type(name),
            "content_sha256": hashlib.sha256(content).hexdigest(),
        }
        return self._client.request(
            "POST",
            "/v1/files",
            params=params,
            content=content,
            headers={"Content-Type": "application/octet-stream"},
        )


class DatasetsApi(_Resource):
    def prepare(
        self,
        file_ref: str,
        *,
        name: str,
        columns: Sequence[Mapping[str, Any]] = (),
        delimiter: str = ",",
        header: bool = True,
        null_values: Sequence[str] = ("",),
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Prepares a dataset from an uploaded CSV file and returns a preview. Nothing is saved yet.

        Leave out ``columns`` to keep the file's own. Otherwise name every column, in order, with
        its exact name and a ``dtype`` in Backend's native import types: utf8, int64, float64,
        bool, date32 or timestamp[ns,UTC].
        """
        body = {
            "file_ref": file_ref,
            "request_id": request_id or uuid.uuid4().hex,
            "name": name,
            "options": {
                "format": "csv",
                "delimiter": delimiter,
                "header": header,
                "null_values": list(null_values),
                "columns": [dict(c) for c in columns],
            },
        }
        return self._client.request("POST", "/v1/datasets", json=body)

    def save(self, draft_ref: str, *, name: str) -> dict[str, Any]:
        """Saves a prepared dataset; research can then find and use it. Sent once, like answer."""
        body = {"decisions": [{"action": "save", "draft_ref": draft_ref, "name": name}]}
        return self._client.request("POST", "/v1/datasets/reviews", json=body, deduplicated=False)


class Epoch:
    """A v1 API client. Close it when done, or use it in a `with` block."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        api_url: str | None = None,
        timeout: float = 30.0,
        max_retries: int = 2,
        http: httpx.Client | None = None,
    ) -> None:
        self.api_url = (api_url or os.environ.get("EPOCH_API_URL") or DEFAULT_API_URL).rstrip("/")
        key = api_key or os.environ.get("EPOCH_API_KEY")
        if key:
            self._token: Callable[[], str] = lambda: key
        else:
            # Without a key, the browser sign-in from `epoch login` renews short-lived tokens.
            from .sign_in import SignInError, stored_session

            try:
                session = stored_session(self.api_url)
            except SignInError as error:
                raise ValueError(str(error)) from error
            if session is None:
                raise ValueError("Pass api_key, set EPOCH_API_KEY, or sign in with `epoch login`")
            self._token = session
        self.max_retries = max_retries
        self._http = http or httpx.Client(timeout=timeout)
        self._headers = {"User-Agent": "epoch-sdk-python", "Epoch-Features": "ai-text-skipped-v1"}
        self.research = ResearchApi(self)
        self.executions = ExecutionsApi(self)
        self.responses = ResponsesApi(self)
        self.outputs = OutputsApi(self)
        self.files = FilesApi(self)
        self.datasets = DatasetsApi(self)

    def _authorization(self) -> dict[str, str]:
        from .sign_in import SignInError, SignInUnavailable

        try:
            token = self._token()
        except SignInError as error:
            # Report sign-in failures as the client's own errors; an unreachable service is retryable.
            unavailable = isinstance(error, SignInUnavailable)
            raise EpochApiError(Problem(
                title=str(error), status=503 if unavailable else 401,
                code="TEMPORARILY_UNAVAILABLE" if unavailable else "UNAUTHENTICATED",
                retryable=unavailable)) from error
        return {"Authorization": f"Bearer {token}"}

    def __repr__(self) -> str:  # Never shows the key.
        return f"Epoch(api_url={self.api_url!r})"

    def close(self) -> None:
        self._http.close()
        close = getattr(self._token, "close", None)  # a signed-in session's own client
        if callable(close):
            close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
        deduplicated: bool = True,
    ) -> Any:
        """One call, retried when the server marks its problem retryable.

        Starting work reuses one Idempotency-Key, so a retry attaches to the same work. A call the
        server does not deduplicate is retried only after a rate limit, which refuses it before
        any work.
        """
        sent = {**self._headers, **self._authorization(), **(headers or {})}
        if method == "POST" and deduplicated:
            sent["Idempotency-Key"] = idempotency_key or uuid.uuid4().hex
        query = {k: v for k, v in (params or {}).items() if v is not None}
        for attempt in range(self.max_retries + 1):
            last = attempt == self.max_retries
            try:
                response = self._http.request(
                    method,
                    self.api_url + path,
                    json=json,
                    params=query,
                    content=content,
                    headers=sent,
                )
            except httpx.TransportError:
                # A lost reply may follow work that was done: only a deduplicated call is sent again.
                if last or not deduplicated:
                    raise
                time.sleep(min(8.0, 0.5 * 2**attempt))
                continue
            if response.is_success:
                return response.json()
            problem = _problem(response)
            if not last and problem.retryable and (deduplicated or response.status_code == 429):
                time.sleep(_retry_after(response, attempt))
                continue
            raise _api_error(problem, retry_after=_header_seconds(response))
        raise AssertionError("unreachable")

    def retrying[T](self, read: Callable[[], T]) -> T | None:
        """A read inside a wait loop: a passing outage means "not yet", not a failure."""
        try:
            return read()
        except EpochApiError as error:
            if not error.problem.retryable:
                raise
            return None
        except httpx.TransportError:
            return None

    def stream(
        self,
        path: str,
        last_event_id: str | None,
        *,
        deadline: float | None = None,
        waiting: str = "The stream is still open",
    ) -> Iterator[tuple[str | None, dict[str, Any]]]:
        headers = {**self._headers, **self._authorization(), "Accept": "text/event-stream"}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        # The server sends a comment every 15 seconds, so a minute without bytes is a dead connection.
        with self._http.stream(
            "GET", self.api_url + path, headers=headers, timeout=httpx.Timeout(30.0, read=60.0)
        ) as response:
            if not response.is_success:
                response.read()
                raise _api_error(_problem(response), retry_after=_header_seconds(response))
            event_id: str | None = None
            data: list[str] = []
            for line in response.iter_lines():
                # Keep-alive comments arrive every 15 seconds, so a deadline is noticed in time.
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError(waiting)
                if not line:
                    if data:
                        yield event_id, json.loads("\n".join(data))
                    event_id, data = None, []
                elif not line.startswith(":"):
                    field, _, value = line.partition(":")
                    value = value.removeprefix(" ")
                    if field == "data":
                        data.append(value)
                    elif field == "id":
                        event_id = value


def _path(value: str) -> str:
    return quote(value, safe="")


def _media_type(name: str) -> str:
    suffix = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    return {
        "csv": "text/csv",
        "tsv": "text/tab-separated-values",
        "json": "application/json",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pdf": "application/pdf",
    }.get(suffix, "application/octet-stream")


def _header_seconds(response: httpx.Response) -> float | None:
    try:
        return min(30.0, max(0.0, float(response.headers["Retry-After"])))
    except (KeyError, ValueError):
        return None


def _retry_after(response: httpx.Response, attempt: int) -> float:
    seconds = _header_seconds(response)
    return seconds if seconds is not None else min(8.0, 0.5 * 2**attempt)


def _pause(poll_interval: float, deadline: float | None, waiting: str) -> float:
    """How long a wait loop sleeps before reading again; at the deadline it gives up."""
    if deadline is None:
        return poll_interval
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(waiting)
    return min(poll_interval, remaining)


def _problem(response: httpx.Response) -> Problem:
    try:
        problem = Problem.model_validate(response.json())
        if response.status_code == 403 and problem.code == "USAGE_LIMIT_REACHED":
            return problem.model_copy(update={"status": 403, "retryable": False})
        return problem
    except (ValueError, ValidationError):
        return Problem(
            title=response.reason_phrase or "Request failed",
            status=response.status_code,
            code="TEMPORARILY_UNAVAILABLE" if response.status_code >= 500 else "INVALID_REQUEST",
            retryable=response.status_code in RETRYABLE,
        )
