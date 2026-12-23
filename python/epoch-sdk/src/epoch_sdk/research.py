"""Research admission and completion over the existing two native clients."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Literal, TypedDict
from uuid import uuid4

import httpx
from stratifyx import (
    DatePeriodConfig,
    ExecutionOptions,
    ExecutionParameterValue,
    ExecutionReportReference,
    SdkContractRunParameters,
    SdkExecutionRecord,
)
from stratifyx.core.api_error import ApiError
from stratifyx.types.error_response import ErrorResponse as NativeErrorResponse
from stratifyx.types.job_list_item import JobListItem

from .contracts import (
    Contract,
    DomainError,
    ErrorResponse,
    OutputRequest,
    RunParameters,
    RunRequest,
    TextOutputRequest,
)
from .credentials import Token
from .datasets import DatasetClient
from .documents import DocumentClient
from .errors import EpochError
from .extensions import ExecutionExtensionClient
from .files import FileClient
from .files_api.core.api_error import ApiError as FilesApiError
from .output_validation import declarations_match, validate_outputs
from .research_operations import (
    ExecutionAttachment,
    ResearchLaunch,
    ResearchOperationsClient,
    ResearchPhase,
    ResearchRecord,
    ResearchRuntime,
)
from .responses import ResearchAnswerRevision, ResponseTablePage, SavedResearchResponse
from .sources import SourceClient
from .supervisor import (
    ChosenExecution,
    InProgress,
    InterruptResponse,
    NeedsInput,
    NoExecution,
    PublishedAnswer,
    SavedStudy,
    SupervisorClient,
    SupervisorResult,
    WorkflowHandle,
)

if TYPE_CHECKING:
    from .session import EventHandler, ResearchSession


class _TaskOverrides(TypedDict, total=False):
    parameters: RunParameters
    auto_ingest: bool


class _PreparedOutputOptions(TypedDict, total=False):
    thread_id: str
    report_template: ExecutionReportReference
    execution_parameter_bindings: dict[str, ExecutionParameterValue]


class ResearchAccepted(Contract):
    status: Literal["accepted"] = "accepted"
    request_id: str
    operation_id: str | None = None


class ResearchCompleted(Contract):
    status: Literal["succeeded"] = "succeeded"
    request_id: str
    reusable_study: SavedStudy | None = None
    response: ResearchAnswerRevision
    operation_id: str | None = None


class ExecutionAccepted(Contract):
    status: Literal["accepted"] = "accepted"
    request_id: str
    operation_id: str
    execution_id: str


class ResearchFailure(ErrorResponse):
    request_id: str


class ResearchError(EpochError):
    def __init__(self, response: ResearchFailure):
        super().__init__(response.error, execution_id=response.execution_id)
        self.request_id = response.request_id
        self.response = response


type ResearchResult = ResearchAccepted | ResearchCompleted | NeedsInput | InProgress

# A research is complete when the agent's turn that answers it has ended. A turn
# that still shows as running this long after Backend recorded its outcome is
# reported complete with the outputs that exist.


def _native_reason(error: ApiError) -> str | None:
    """The service's own words for a refusal, if its reply has any."""
    try:
        return NativeErrorResponse.model_validate(error.body).message or None
    except ValueError:
        return None


@asynccontextmanager
async def _boundary(request_id: str | None) -> AsyncGenerator[None, None]:
    """Preserve request identity on failure; never retry or resubmit unknown work."""
    from .api import UsageLimitReached
    try:
        yield
    except UsageLimitReached:
        # A normal ended graph turn is not a failed Backend publication. Keep
        # its typed terminal guidance without writing a synthetic native error.
        raise
    except ResearchError:
        raise
    except (EpochError, ApiError, FilesApiError, httpx.HTTPError, ValueError) as error:
        execution_id: str | None = None
        if isinstance(error, EpochError):
            detail = error.error
            execution_id = error.execution_id
        elif isinstance(error, ValueError):
            detail = DomainError(code="INVALID_STATE", message=str(error), retryable=False)
        else:
            status = (
                error.status_code
                if isinstance(error, (ApiError, FilesApiError))
                else (
                    error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
                )
            )
            code = {
                400: "INVALID_REQUEST",
                401: "UNAUTHENTICATED",
                403: "FORBIDDEN",
                404: "NOT_FOUND",
                409: "INVALID_STATE",
                422: "INVALID_REQUEST",
                429: "RATE_LIMITED",
            }.get(status or 0, "TEMPORARILY_UNAVAILABLE")
            detail = DomainError.model_validate(
                {
                    "code": code,
                    "message": (
                        f"Research service returned HTTP {status}."
                        if status
                        else "The service connection failed. Read the same request status; do not resubmit."
                    ),
                    "retryable": status is None or status == 429 or status >= 500,
                }
            )
        if request_id is None:
            raise EpochError(detail, execution_id=execution_id) from error
        failure = ResearchFailure.model_validate(
            {
                "request_id": request_id,
                "error": detail.to_wire(),
                **({"execution_id": execution_id} if execution_id is not None else {}),
            }
        )
        raise ResearchError(failure) from error


class EpochClient(DatasetClient, FileClient, DocumentClient, SourceClient, ExecutionExtensionClient):
    """Research explicitly; prepared study execution remains a separate action.

    Platform owns accepted requests; Backend owns response artifacts. LangGraph owns the
    checkpointed conversation. A client instance owns neither an outcome cache
    nor a second thread store.
    """

    def __init__(self, supervisor: SupervisorClient):
        self.supervisor = supervisor
        self.backend = supervisor.backend
        self.catalogue = supervisor.catalogue
        self.document_http = supervisor.document_http
        self.source_connections = supervisor.source_connections
        self.platform_files = supervisor.platform_files
        self.files_api = supervisor.files_api

    @property
    def research_operations(self) -> ResearchOperationsClient:
        return self.supervisor.research_operations

    @classmethod
    def connect(
        cls,
        *,
        graph_url: str,
        backend_url: str,
        platform_url: str | None = None,
        token: Token,
        assistant_id: str = "epoch-ai",
        ui_url: str | None = None,
    ) -> EpochClient:
        """Connect with a token string, or a provider every request awaits (see SupervisorClient)."""
        return cls(
            SupervisorClient.connect(
                graph_url=graph_url,
                backend_url=backend_url,
                platform_url=platform_url,
                token=token,
                assistant_id=assistant_id,
                ui_url=ui_url,
            )
        )

    async def aclose(self) -> None:
        await self.supervisor.aclose()

    def session(
        self,
        request: RunRequest | None = None,
        *,
        operation_id: str,
        thread_id: str | None = None,
    ) -> ResearchSession:
        """Observe/continue one server-owned research operation without a renderer.

        Supply a request to create-or-attach. Omit it to reconnect read-only to
        an existing operation. No local session file or second graph is created.
        """
        from .session import ResearchSession

        return ResearchSession(self, request, operation_id=operation_id, thread_id=thread_id)

    async def run(
        self,
        task: RunRequest | str | None = None,
        *,
        operation_id: str | None = None,
        thread_id: str | None = None,
        context: list[str] | None = None,
        outputs: list[OutputRequest] | None = None,
        parameters: RunParameters | None = None,
        auto_ingest: bool = False,
        interface: Literal["auto", "terminal", "notebook", "headless"] = "auto",
        on_event: EventHandler | None = None,
        request: RunRequest | None = None,
    ) -> ResearchCompleted | NeedsInput:
        """Stream research, collect explicit replies, and display its saved answer.

        Notebook and terminal adapters are optional presentation extras. In a
        noninteractive process this returns structured questions without waiting
        for keyboard input. A plain task defaults to a concise Markdown answer.
        Supply operation_id to reconnect; omit the task to observe saved work.
        Use execute for prepared work. Typed RunRequest callers remain supported.
        """
        from .interactive import run_interactive

        if request is not None:
            if task is not None:
                raise ValueError("Supply task or the legacy request keyword, not both.")
            task = request
        parsed = task
        additions = (context, outputs, parameters)
        if isinstance(parsed, str):
            overrides: _TaskOverrides = {}
            if parameters is not None:
                overrides["parameters"] = parameters
            if auto_ingest:
                overrides["auto_ingest"] = True
            parsed = RunRequest(
                task=parsed,
                context=[] if context is None else context,
                outputs=outputs
                if outputs is not None
                else [
                    TextOutputRequest(
                        name="answer",
                        type="text",
                        format="markdown",
                        instructions="Answer the task concisely using the research evidence.",
                    )
                ],
                **overrides,
            )
        elif any(value is not None for value in additions) or auto_ingest:
            raise ValueError("Supply task fields with a plain task, or put them in RunRequest.")
        if parsed is None and operation_id is None:
            raise ValueError("Supply a task to start work or operation_id to reconnect.")
        return await run_interactive(
            self.session(
                parsed,
                operation_id=operation_id if operation_id is not None else "run-" + uuid4().hex,
                thread_id=thread_id,
            ),
            interface,
            on_event=on_event,
        )

    async def resume(
        self,
        operation_id: str,
        responses: Mapping[str, InterruptResponse],
        *,
        interface: Literal["auto", "terminal", "notebook", "headless"] = "auto",
        on_event: EventHandler | None = None,
    ) -> ResearchCompleted | NeedsInput:
        """Answer this operation's current questions, then continue the same session."""
        from .interactive import run_interactive

        waiting = await self.research_status(operation_id=operation_id)
        if waiting.status != "needs_input":
            raise ValueError("This operation is not waiting for an answer.")
        session = self.session(operation_id=operation_id)
        await session.resume(waiting, responses)
        return await run_interactive(session, interface, on_event=on_event)

    async def status(
        self,
        operation_id: str,
        *,
        kind: Literal["run", "execute"] = "run",
    ) -> ResearchResult | ChosenExecution | ExecutionAccepted:
        """Read one operation; never submit, resume or execute work."""
        if kind == "run":
            return await self.research_status(operation_id=operation_id)
        if kind == "execute":
            return await self.execution_operation(operation_id)
        raise ValueError("Operation kind must be run or execute.")

    async def execute(
        self,
        reference: SavedStudy | str,
        *,
        period: DatePeriodConfig,
        execution: ExecutionOptions | None = None,
        operation_id: str | None = None,
    ) -> ChosenExecution:
        """Run prepared work and wait for completion and any saved response plan.

        Waiting only reads the accepted operation. Cancelling this local observer
        does not cancel Backend work. execute_saved remains the admission-only API.
        """
        if operation_id is not None and (not operation_id.strip() or operation_id != operation_id.strip()):
            raise ValueError("Provide an exact nonblank operation_id")
        current = await self.execute_saved(
            reference, period=period, execution=execution, operation_id=operation_id
        )
        operation_id = current.operation_id
        if operation_id is None:
            raise ValueError("Prepared execution has no accepted native operation identity")
        while True:
            if isinstance(current, ChosenExecution):
                state = current.execution.status.value
                if state == "completed":
                    return current
                if state in {"failed", "cancelled"}:
                    raise EpochError(
                        DomainError(
                            code="EXECUTION_FAILED",
                            message=f"Prepared execution {state}.",
                            retryable=False,
                        ),
                        execution_id=current.execution.id,
                    )
            await asyncio.sleep(1)
            current = await self.execution_operation(operation_id)

    async def read(
        self,
        response_id: str,
        *,
        table: str | None = None,
        version: int | None = None,
        offset: int = 0,
        page_size: int = 1000,
    ) -> SavedResearchResponse | ResponseTablePage:
        """Read an answer or one table page from Backend, without starting work."""
        if table is None:
            if offset != 0 or page_size != 1000:
                raise ValueError("Table paging options require a table name.")
            return await self.response(response_id, version=version)
        return await self.response_table(
            response_id, table, version=version, offset=offset, page_size=page_size
        )

    async def response(
        self, response_id: str, *, version: int | None = None
    ) -> ResearchAnswerRevision:
        """Read an immutable answer revision from Platform."""
        return await self.supervisor.response(response_id, version=version)

    async def response_table(
        self,
        response_id: str,
        name: str,
        *,
        version: int | None = None,
        offset: int = 0,
        page_size: int = 1000,
    ) -> ResponseTablePage:
        return await self.supervisor.response_table(
            response_id, name, version=version, offset=offset, page_size=page_size
        )

    async def iter_response_table(
        self,
        response_id: str,
        name: str,
        *,
        version: int | None = None,
        page_size: int = 1000,
    ) -> AsyncIterator[ResponseTablePage]:
        async for page in self.supervisor.iter_response_table(
            response_id, name, version=version, page_size=page_size
        ):
            yield page

    async def execute_saved(
        self,
        reference: SavedStudy | str,
        *,
        period: DatePeriodConfig,
        execution: ExecutionOptions | None = None,
        operation_id: str | None = None,
    ) -> ChosenExecution | ExecutionAccepted:
        """Start/attach prepared work; a string reference is a completed research handle."""
        explicit_operation = operation_id is not None
        if operation_id is None:
            operation_id = "execute-" + uuid4().hex
        async with _boundary(None):
            accepted = None
            if explicit_operation and (isinstance(reference, str) or reference.report_template is None):
                try:
                    accepted = await self.backend.sdk_requests.get_sdk_execution_request_by_handle(
                        operation_id, request_options={"max_retries": 0}
                    )
                except ApiError as error:
                    if error.status_code != 404:
                        raise
                if accepted is not None and accepted.request.operation_id != operation_id:
                    raise ValueError("The native handle returned another execution operation")
            if isinstance(reference, str):
                if accepted is None:
                    research = await self.research_status(operation_id=reference)
                    if not isinstance(research, ResearchCompleted) or research.reusable_study is None:
                        raise ValueError("The research operation has no completed prepared study")
                    reference = research.reusable_study
                else:
                    bound = await self.research_operations.get_sdk_request_by_handle(
                        reference, request_options={"max_retries": 0}
                    )
                    pinned = await self._pinned_answer(bound)
                    original = bound.source_execution_id or pinned.primary_execution_id
                    accepted_request = accepted.request
                    template_id = accepted_request.report_template.request_id if accepted_request.report_template else None
                    if (bound.operation_id != reference or original is None or pinned.reuse_limitation is not None
                            or not any(source.execution_id == original for source in pinned.sources)
                            or accepted_request.source_execution_id != original
                            or accepted_request.thread_id != pinned.thread_id
                            or template_id != (bound.native_execution_request_id if bound.source_execution_id else None)
                            or (bound.source_execution_id is None and accepted_request.study_id != pinned.study_id)):
                        raise ValueError("The saved execution handle differs from the pinned research source")
                    reference = SavedStudy(study_id=accepted_request.study_id, source_execution_id=original,
                                           thread_id=accepted_request.thread_id,
                                           report_template=accepted_request.report_template)
            bindings = None
            if reference.report_template is None:
                if accepted is None:
                    captured, bindings = await self._ordinary_replay_source(reference)
                else:
                    # Native Create owns exact request comparison. Reconnecting
                    # uses its frozen settings without reopening an old source.
                    captured = accepted.request.parameters.execution
                    bindings = accepted.request.execution_parameter_bindings
                if execution is None:
                    execution = captured
            parameters = (
                RunParameters(period=period)
                if execution is None
                else RunParameters(period=period, execution=execution)
            )
            try:
                native_parameters = SdkContractRunParameters.model_validate(parameters.to_wire())
                options: _PreparedOutputOptions = {}
                if reference.thread_id is not None:
                    options["thread_id"] = reference.thread_id
                if reference.report_template is not None:
                    options["report_template"] = reference.report_template
                if bindings is not None:
                    options["execution_parameter_bindings"] = bindings
                record = await self.backend.sdk_requests.create_sdk_execution_request(
                    operation_id=operation_id, study_id=reference.study_id,
                    source_execution_id=reference.source_execution_id, parameters=native_parameters,
                    **options, request_options={"max_retries": 0},
                )
            except ApiError as error:
                if error.status_code in (400, 422) and (reason := _native_reason(error)) is not None:
                    raise EpochError(DomainError(code="INVALID_REQUEST", message=reason, retryable=False)) from error
                if error.status_code == 409:
                    raise await self._execution_admission_conflict(operation_id, error) from error
                raise
            return await self._execution_operation(record)

    async def _ordinary_replay_source(
        self, reference: SavedStudy, job: JobListItem | None = None,
    ) -> tuple[ExecutionOptions | None, dict[str, ExecutionParameterValue] | None]:
        """Read the actual owned configuration; the caller supplies only the new period/override."""
        if job is None:
            job = await self.supervisor.execution(reference.source_execution_id)
        snapshot = await self.backend.studies_executions.get_the_per_execution_study_snapshot_as_run_source_assets_screen(
            reference.source_execution_id, request_options={"max_retries": 0}
        )
        if (job.id != reference.source_execution_id or job.definition_id != reference.study_id
                or snapshot.execution_id != job.id or snapshot.definition_id != job.definition_id
                or job.execution_type not in {"research", "backtest"}
                or job.parent_execution_id is not None or job.visibility not in {None, "primary"}
                or snapshot.execution_input is not None or snapshot.study.authoring_origin.value != "agent"):
            raise ValueError("The prepared study differs from its owned ordinary execution snapshot")
        captured = (ExecutionOptions.model_validate(job.trading.model_dump(mode="json", exclude_none=True))
                    if job.trading is not None else None)
        return captured, snapshot.execution_parameter_bindings

    async def _ordinary_answer(
        self, record: SdkExecutionRecord, answer: SavedResearchResponse | None = None,
    ) -> SavedResearchResponse | None:
        """Verify a single ordinary calculation's exact native publication and optional answer."""
        outputs = record.extension_outputs
        if (record.request.input_tables is not None or record.request.report_template is not None or record.error is not None
                or record.output_cancelled is True
                or record.execution_status is None or record.execution_status.value != "Completed"
                or record.response_phase is None or record.response_phase.value != "outputs_recorded"
                or outputs is None):
            raise ValueError("The ordinary study has no confirmed required-output publication")
        provenance = outputs.provenance
        if (provenance.execution_id != record.execution_id or provenance.study_id != record.request.study_id
                or provenance.source_execution_id != (record.request.source_execution_id or "")
                or provenance.additional_sources != record.request.additional_sources
                or any(provenance.execution_parameter_bindings.get(name) != value
                       for name, value in (record.request.execution_parameter_bindings or {}).items())):
            raise ValueError("The ordinary publication differs from its exact execution/output pins")
        if outputs.response is None:
            if answer is not None:
                raise ValueError("The accepted execution has no prepared answer")
            return None
        if answer is None:
            answer = await self._read_execution_answer(record)
        if (answer is None or answer.primary_execution_id != record.execution_id
                or answer.study_id != record.request.study_id or answer.extension != provenance
                or answer.thread_id != (record.request.thread_id or record.execution_id)):
            raise ValueError("The answer differs from the exact accepted execution output")
        return answer

    async def _execution_admission_conflict(self, operation_id: str, error: ApiError) -> EpochError:
        # Native checks an existing operation before evaluating a new plan.
        # Other 409s (for example a frozen period) reject before admission;
        # changing the ID cannot repair those and may duplicate accepted work.
        try:
            await self.backend.sdk_requests.get_sdk_execution_request_by_handle(
                operation_id, request_options={"max_retries": 0}
            )
        except ApiError as observation:
            if observation.status_code != 404:
                raise
            message = _native_reason(error) or "The saved execution was rejected before admission."
            return EpochError(DomainError(code="INVALID_STATE", message=message, retryable=False))
        return EpochError(
            DomainError(
                code="IDEMPOTENCY_CONFLICT",
                message="This operation ID already has different accepted inputs. Use a new operation ID.",
                retryable=False,
            )
        )

    async def execution_operation(self, operation_id: str) -> ChosenExecution | ExecutionAccepted:
        """Read this prepared execution operation; start no job or agent."""
        async with _boundary(None):
            record = await self.backend.sdk_requests.get_sdk_execution_request_by_handle(
                operation_id,
                request_options={"max_retries": 0},
            )
            return await self._execution_operation(record)

    async def _execution_operation(
        self, record: SdkExecutionRecord
    ) -> ChosenExecution | ExecutionAccepted:
        # Older server/client pairs can still decode this removed option.
        # An old plan operation must never become a new ordinary execution.
        if "response_plan" in record.request.model_dump(mode="json", exclude_none=True):
            raise ValueError("Response-plan execution is retired; read its saved answer directly")
        if record.error is not None:
            failure = ErrorResponse.model_validate_json(
                record.error.model_dump_json(by_alias=True, exclude_unset=True)
            )
            raise EpochError(failure.error, execution_id=record.execution_id)
        if record.execution_status is not None and record.execution_status.value in {"Failed", "Cancelled"}:
            raise EpochError(DomainError(code="EXECUTION_FAILED",
                message=f"Prepared numerical execution {record.execution_status.value.lower()}.",
                retryable=False), execution_id=record.execution_id)
        if record.response_phase is not None and record.response_phase.value == "failed":
            raise EpochError(DomainError(code="OUTPUT_VALIDATION_FAILED",
                message="The required study outputs failed without a confirmed answer.",
                retryable=False), execution_id=record.execution_id)
        accepted = ExecutionAccepted(
            request_id=record.request_id,
            operation_id=record.request.operation_id,
            execution_id=record.execution_id,
        )
        try:
            job = await self.supervisor.execution(record.execution_id)
        except ApiError as error:
            if error.status_code == 404 and record.phase.value == "accepted":
                return accepted
            raise
        if job.id != record.execution_id or job.definition_id != record.request.study_id:
            raise ValueError("The native execution differs from its accepted operation")
        if (record.request.report_template is not None
                or record.response_phase is not None) and (
            record.response_phase is None or record.response_phase.value != "outputs_recorded"
        ):
            return accepted
        result = ChosenExecution(
            execution=job,
            request_id=record.request_id,
            operation_id=record.request.operation_id,
            reusable_study=SavedStudy(
                study_id=record.request.study_id,
                source_execution_id=record.execution_id,
                thread_id=record.request.thread_id,
            ),
        )
        if record.request.report_template is not None:
            if record.report_request_id is None or record.report_request is None:
                raise ValueError("The completed source has no exact frozen report operation")
            child = await self.backend.sdk_requests.get_sdk_execution_request(
                record.report_request_id, request_options={"max_retries": 0}
            )
            if (job.status.value != "completed" or child.request_id != record.report_request_id
                    or child.execution_id == record.execution_id
                    or child.request != record.report_request or child.request.input_tables is None
                    or child.request.report_template is not None or child.request.research_request_id is not None
                    or child.request.source_execution_id != record.execution_id
                    or child.error is not None or child.extension_outputs is None
                    or child.output_cancelled is True
                    or child.execution_status is None or child.execution_status.value != "Completed"
                    or child.response_phase is None or child.response_phase.value != "outputs_recorded"
                    or child.extension_outputs.provenance.source_execution_id != record.execution_id
                    or child.extension_outputs.provenance.additional_sources != child.request.additional_sources
                    or child.extension_outputs.provenance.execution_id != child.execution_id
                    or child.extension_outputs.provenance.study_id != child.request.study_id
                    or child.extension_outputs.provenance.base_presentation != child.request.base_presentation
                    or any(child.extension_outputs.provenance.execution_parameter_bindings.get(name) != value
                           for name, value in (child.request.execution_parameter_bindings or {}).items())
):
                raise ValueError("The report outcome differs from the admitted original and frozen report")
            try:
                response = await self._read_execution_answer(child)
            except ApiError as error:
                if error.status_code == 404:
                    return accepted
                raise
            study = result.reusable_study.model_copy(update={"report_template": record.request.report_template})
            result = result.model_copy(update={"response": response, "reusable_study": study, "report": child})
        elif record.response_phase is not None:
            try:
                response = await self._ordinary_answer(record)
            except ApiError as error:
                if error.status_code == 404:
                    return accepted
                raise
            result = result.model_copy(update={"response": response})
        return result

    async def execution(self, execution_id: str) -> JobListItem:
        """Read queued/running/completed native status without a supervisor call."""
        try:
            async with _boundary(None):
                return await self.supervisor.execution(execution_id)
        except EpochError as error:
            raise EpochError(error.error, execution_id=execution_id) from error

    @staticmethod
    def _handle(record: ResearchRecord) -> WorkflowHandle:
        if record.runtime is None:
            raise ValueError("This research request has no supervisor runtime")
        return WorkflowHandle(
            request_id=record.request_id,
            thread_id=record.runtime.thread_id,
            assistant_id=record.runtime.assistant_id,
            execution_ids_before=record.runtime.execution_ids_before,
            outcome_ids_before=record.runtime.outcome_ids_before,
            run_id=record.graph_run_id,
            operation_id=record.operation_id,
        )

    async def research(
        self,
        request: RunRequest,
        *,
        thread_id: str | None = None,
        operation_id: str | None = None,
        wait: bool = True,
        execution_attachments: list[ExecutionAttachment] | None = None,
    ) -> ResearchResult:
        request = RunRequest.model_validate(request.to_wire())
        if request.study_id is not None or request.source_execution_id is not None:
            raise ValueError("Use the separate saved-study execution action for prepared work")
        if request.auto_ingest:
            raise ValueError("Automatic ingestion is outside the core research capability")
        return await self._research_operation(
            request, operation_id or f"research-{uuid4().hex}", thread_id, wait=wait,
            execution_attachments=execution_attachments,
        )

    async def _research_operation(
        self, request: RunRequest, operation_id: str, thread_id: str | None, *, wait: bool = True,
        execution_attachments: list[ExecutionAttachment] | None = None,
    ) -> ResearchResult:
        request = RunRequest.model_validate(request)
        if request.study_id is not None or request.source_execution_id is not None:
            raise ValueError("Research builds a study; use execute_saved for prepared work")
        async with _boundary(None):
            launch = (
                ResearchLaunch(assistant_id=self.supervisor.assistant_id)
                if thread_id is None
                else ResearchLaunch(
                    assistant_id=self.supervisor.assistant_id, thread_id=thread_id
                )
            )
            try:
                record = await self.research_operations.create_sdk_request(
                    request=request,
                    operation_id=operation_id,
                    launch=launch,
                    **({"execution_attachments": execution_attachments} if execution_attachments else {}),
                    request_options={"max_retries": 0},
                )
            except ApiError as error:
                if error.status_code == 422 and execution_attachments:
                    raise EpochError(
                        DomainError(
                            code="INVALID_REQUEST",
                            message="Attach a completed saved execution you can access.",
                            retryable=False,
                        )
                    ) from error
                if error.status_code == 409:
                    raise EpochError(
                        DomainError(
                            code="IDEMPOTENCY_CONFLICT",
                            message="This operation ID already has different accepted inputs. Use a new operation ID.",
                            retryable=False,
                        )
                    ) from error
                raise
        async with _boundary(record.request_id):
            record = await self.research_operations.get_sdk_request(
                record.request_id, request_options={"max_retries": 0}
            )
            if (
                record.response_version is not None
                or record.error is not None
                or (record.native_execution_request_id is not None and record.graph_run_id is None)
            ):
                return await self._reattached(record.request_id, wait=wait)
            if record.runtime is None:
                try:
                    handle = await self.supervisor.prepare_operation(record.request_id, thread_id)
                except ValueError:
                    # Another same-ID caller may already have reached a question
                    # after this caller read its admission response.
                    record = await self.research_operations.get_sdk_request(
                        record.request_id, request_options={"max_retries": 0}
                    )
                    if record.runtime is None:
                        raise
                else:
                    try:
                        record = await self.research_operations.update_sdk_request(
                            record.request_id,
                            expected_version=record.version,
                            runtime=ResearchRuntime(
                                thread_id=handle.thread_id,
                                assistant_id=handle.assistant_id,
                                execution_ids_before=handle.execution_ids_before,
                                outcome_ids_before=handle.outcome_ids_before,
                            ),
                            request_options={"max_retries": 0},
                        )
                    except ApiError as error:
                        if error.status_code != 409:
                            raise
                        record = await self.research_operations.get_sdk_request(
                            record.request_id, request_options={"max_retries": 0}
                        )
            if (
                record.response_version is not None
                or record.error is not None
                or (record.native_execution_request_id is not None and record.graph_run_id is None)
            ):
                return await self._reattached(record.request_id, wait=wait)
            if record.graph_run_id is None and record.response_version is None:
                try:
                    await self.supervisor.start_operation(self._handle(record), request.task)
                except httpx.HTTPStatusError as error:
                    if error.response.status_code != 409:
                        raise
                record = await self.research_operations.get_sdk_request(
                    record.request_id, request_options={"max_retries": 0}
                )
                if (
                    record.response_version is not None
                    or record.error is not None
                ):
                    return await self._reattached(record.request_id, wait=wait)
                if record.graph_run_id is None:
                    raise ValueError(
                        "The conversation is busy; this operation has not started a native run. Reattach when it is available."
                    )
            if (
                record.response_version is not None
                or record.error is not None
            ):
                return await self._reattached(record.request_id, wait=wait)
            if not wait:
                return await self._reattached(record.request_id, wait=wait)
            return await self._finish(
                record.request_id, await self.supervisor.join_operation(self._handle(record))
            )

    async def resume_research(
        self,
        waiting: NeedsInput,
        responses: Mapping[str, InterruptResponse],
        *,
        wait: bool = True,
    ) -> ResearchResult:
        async with _boundary(waiting.handle.request_id):
            record = await self.research_operations.get_sdk_request(
                waiting.handle.request_id,
                request_options={"max_retries": 0},
            )
            handle = self._handle(record)
            if waiting.handle.model_copy(update={"run_id": None}) != handle.model_copy(
                update={"run_id": None}
            ):
                raise ValueError("The pending handle differs from the accepted research runtime")
            if record.operation_id is not None and (
                record.response_version is not None
                or record.error is not None
                or record.graph_run_id != waiting.handle.run_id
            ):
                return await self.research_status(record.request_id)
            if record.phase.value not in {"active", "needs_input"}:
                raise ValueError("The research request is already closed")
            try:
                if wait:
                    outcome = await self.supervisor.resume(waiting, responses)
                else:
                    if record.operation_id is None:
                        raise ValueError("Nonblocking resume requires a readable operation_id")
                    await self.supervisor.start_resume(waiting, responses)
                    return await self.research_status(record.request_id)
            except httpx.HTTPStatusError as error:
                if record.operation_id is None or error.response.status_code != 409:
                    raise
                return await self.research_status(record.request_id)
            return await self._finish(record.request_id, outcome)

    async def research_status(
        self, request_id: str | None = None, *, operation_id: str | None = None
    ) -> ResearchResult:
        if (request_id is None) == (operation_id is None):
            raise ValueError("Provide either request_id or operation_id")
        async with _boundary(request_id):
            if operation_id is not None:
                record = await self.research_operations.get_sdk_request_by_handle(
                    operation_id, request_options={"max_retries": 0}
                )
                request_id = record.request_id
            else:
                assert request_id is not None
                record = await self.research_operations.get_sdk_request(
                    request_id, request_options={"max_retries": 0}
                )
            if record.request_id != request_id:
                raise ValueError("Backend returned another request identity")
            if record.error is not None:
                raise ResearchError(
                    ResearchFailure.model_validate(
                        {
                            **record.error.model_dump(
                                mode="json", by_alias=True, exclude_unset=True
                            ),
                            "request_id": request_id,
                        }
                    )
                )
            if record.response_version is not None:
                return await self._completed(record)
            if record.runtime is None or (
                record.operation_id is not None and record.graph_run_id is None
            ):
                accepted = ResearchAccepted(status="accepted", request_id=request_id)
                if record.operation_id is not None:
                    accepted.operation_id = record.operation_id
                return accepted
            return await self._finish(
                request_id,
                await self.supervisor.status(self._handle(record)),
            )

    async def _reattached(self, request_id: str, *, wait: bool) -> ResearchResult:
        result = await self.research_status(request_id)
        if wait and isinstance(result, InProgress):
            return await self._finish(request_id, await self.supervisor.join_operation(result.handle))
        return result

    async def _pinned_answer(self, record: ResearchRecord) -> ResearchAnswerRevision:
        if record.response_id is None or record.response_version is None:
            raise ValueError("The research request has no pinned answer")
        response = await self.response(record.response_id, version=record.response_version)
        if (record.runtime is None or (response.research_request_id or response.request_id) != record.request_id
                or response.thread_id != record.runtime.thread_id
                or not declarations_match(record.request.outputs, response.content.declarations)):
            raise EpochError(DomainError(code="OUTPUT_VALIDATION_FAILED", retryable=False,
                message="The committed answer differs from the accepted research request."))
        # Comparing only the saved declaration permits an omitted intermediate
        # nullable field to erase an explicit caller constraint. Recheck the
        # actual output columns and values against the admitted request too.
        validate_outputs(record.request.outputs, response.content.outputs, execution_id=response.primary_execution_id)
        return response

    async def _completed(self, record: ResearchRecord) -> ResearchCompleted:
        response = await self._pinned_answer(record)
        assert record.runtime is not None
        reusable = None
        execution = record.source_execution_id or response.primary_execution_id
        if (response.reuse_limitation is None and execution is not None
                and any(source.execution_id == execution for source in response.sources)):
            try:
                job = await self.supervisor.execution(execution)
            except ApiError as error:
                if error.status_code != 404:
                    raise
            else:
                if (job.status.value == "completed" and job.execution_type in {"research", "backtest"}
                        and job.parent_execution_id is None and job.visibility in {None, "primary"}):
                    report = (ExecutionReportReference(request_id=record.native_execution_request_id)
                              if record.source_execution_id and record.native_execution_request_id else None)
                    reusable = SavedStudy(study_id=job.definition_id, source_execution_id=execution,
                                          thread_id=record.runtime.thread_id,
                                          **({"report_template": report} if report is not None else {}))
                    if report is not None:
                        try:
                            await self._ordinary_replay_source(reusable, job)
                        except ApiError as error:
                            if error.status_code != 404:
                                raise
                            reusable = None
        completed = ResearchCompleted(status="succeeded", request_id=record.request_id, response=response)
        if reusable is not None:
            completed.reusable_study = reusable
        if record.operation_id is not None:
            completed.operation_id = record.operation_id
        return completed

    async def _fail(
        self,
        record: ResearchRecord,
        error: DomainError,
        execution_id: str | None = None,
    ) -> ResearchError:
        failure = ResearchFailure.model_validate(
            {
                "request_id": record.request_id,
                "error": error.to_wire(),
                **({"execution_id": execution_id} if execution_id is not None else {}),
            }
        )
        wire = ErrorResponse.model_validate(
            {key: value for key, value in failure.to_wire().items() if key != "request_id"}
        )
        await self.research_operations.update_sdk_request(
            record.request_id,
            expected_version=record.version,
            error=ErrorResponse.model_validate(wire.to_wire()),
            failure_graph_run_id=record.graph_run_id,
            request_options={"max_retries": 0},
        )
        return ResearchError(failure)

    async def _finish(self, request_id: str, outcome: SupervisorResult) -> ResearchResult:
        try:
            return await self._finish_once(request_id, outcome)
        except ApiError as error:
            if error.status_code != 409:
                raise
            current = await self.research_operations.get_sdk_request(
                request_id, request_options={"max_retries": 0}
            )
            if current.operation_id is None:
                raise
            if (
                isinstance(outcome, NeedsInput)
                and current.error is None
                and current.response_version is None
                and current.graph_run_id == outcome.handle.run_id
            ):
                # A phase hint is advisory. A duplicate observer must receive the
                # same questions even when its write lost the metadata CAS.
                return outcome
            return await self.research_status(request_id)

    async def _finish_once(self, request_id: str, outcome: SupervisorResult) -> ResearchResult:
        record = await self.research_operations.get_sdk_request(
            request_id,
            request_options={"max_retries": 0},
        )
        if record.response_version is not None:
            return await self._completed(record)
        if record.error is not None:
            return await self.research_status(request_id)
        if (
            record.operation_id is not None
            and outcome.handle is not None
            and record.graph_run_id != outcome.handle.run_id
        ):
            return await self.research_status(request_id)
        if isinstance(outcome, NeedsInput):
            if record.interaction == "one_shot":
                raise await self._fail(record, DomainError(code="EXECUTION_FAILED",
                    message="One-shot research stopped at an unsupported input boundary.", retryable=False))
            if record.phase.value != "needs_input":
                await self.research_operations.update_sdk_request(
                    request_id,
                    expected_version=record.version,
                    phase=ResearchPhase.NEEDS_INPUT,
                    request_options={"max_retries": 0},
                )
            return outcome
        if isinstance(outcome, InProgress):
            return outcome
        if isinstance(outcome, NoExecution):
            raise await self._fail(
                record,
                outcome.publication_error
                or DomainError(
                    code="OUTPUT_VALIDATION_FAILED"
                    if outcome.publication_failed
                    else "EXECUTION_FAILED",
                    message=outcome.reason,
                    retryable=False,
                ),
                outcome.execution_id,
            )
        # A graph receipt cannot commit or replace an answer. The publisher and
        # the terminal observer may race, so refresh before recording failure.
        committed = await self.research_operations.get_sdk_request(request_id)
        if committed.response_id is not None:
            return await self._completed(committed)
        if committed.error is not None or committed.version != record.version:
            return await self.research_status(request_id)
        raise await self._fail(record, DomainError(
            code="OUTPUT_VALIDATION_FAILED", retryable=False,
            message="The research attempt ended without a committed answer.",
        ), outcome.response.primary_execution_id if isinstance(outcome, PublishedAnswer) else None)
