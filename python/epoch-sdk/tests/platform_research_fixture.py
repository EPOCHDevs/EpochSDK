"""Compose separate native/lifecycle clients over a fixture's shared HTTP server.

A real front door routes the same paths to distinct owners. The native HTTP
mock stays reused here so existing workflow cases retain their fixtures; route
ownership itself is covered by test_research_operations.py and Platform tests.
"""
from hashlib import sha256

from epoch_sdk.research_operations import ResearchOperationsClient
from epoch_sdk.supervisor import SupervisorClient


def answer_id(label: str) -> str:
    return "rsp_" + sha256(label.encode()).hexdigest()


def answer_source(execution_id: str, *, version: int = 1) -> dict[str, str | int]:
    digest = sha256(execution_id.encode()).hexdigest()
    return {
        "execution_id": execution_id,
        "native_request_id": "req_" + digest[:32],
        "output_version": version,
        "output_sha256": digest,
    }


def supervisor_with_research(graph, backend, **options):
    wrapper = backend._client_wrapper
    header = wrapper.get_headers().get('Authorization', '')
    operations = ResearchOperationsClient(wrapper.get_base_url(), header.removeprefix('Bearer ') or None,
        http=wrapper.httpx_client.httpx_client)
    return SupervisorClient(graph, backend, research_operations=operations, **options)
