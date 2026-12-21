"""Platform-owned forward sessions attached to an approved monitor."""

from __future__ import annotations

import json
import re
from importlib.resources import files
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from .credentials import BearerAuth, Token
from .forward_types import CreateForwardSession, ForwardApproval1, ForwardApproval2, ForwardSession

type ForwardApproval = ForwardApproval1 | ForwardApproval2
_URI = "https://epoch.trade/contracts/platform-monitoring-v1"
_document = json.loads(files("epoch_sdk").joinpath("data/platform-monitoring.openapi.json").read_text())
_registry = Registry().with_resource(_URI, Resource.from_contents({"$schema": "https://json-schema.org/draft/2020-12/schema", **_document}))
_validators = {name: Draft202012Validator({"$ref": f"{_URI}#/components/schemas/{name}"}, registry=_registry)
               for name in ("CreateForwardSession", "ForwardApproval", "ForwardSession")}


class ForwardSessionClient:
    """Reads and controls an owner's session with the normal Platform bearer credential."""

    def __init__(self, base_url: str, token: Token, *, http: httpx.AsyncClient | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}):
            raise ValueError("Forward session origin must use HTTPS or loopback")
        if not parsed.hostname or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError("Invalid Platform origin")
        if http is not None and transport is not None:
            raise ValueError("Pass an HTTP client or a transport, not both")
        self._base = base_url.rstrip("/")
        self._owned = http is None
        self._http = http or httpx.AsyncClient(timeout=12.0, follow_redirects=False, transport=transport)
        self._auth = BearerAuth((lambda: token) if isinstance(token, str) else token, base_url)

    async def aclose(self) -> None:
        if self._owned:
            await self._http.aclose()

    async def _request(self, monitor: str, method: str, suffix: str = "", body: dict | None = None) -> ForwardSession:
        if not re.fullmatch(r"[a-f0-9]{32}", monitor):
            raise ValueError("Invalid monitor ID")
        response = await self._http.request(method, f"{self._base}/api/v1/monitoring/monitors/{monitor}/forward-session{suffix}",
                                            json=body, auth=self._auth, follow_redirects=False)
        response.raise_for_status()
        value = response.json()
        _validators["ForwardSession"].validate(value)
        result = ForwardSession.model_validate(value)
        if result.monitor_id != monitor:
            raise ValueError("Forward session belongs to another monitor")
        return result

    async def create(self, monitor: str, request: CreateForwardSession) -> ForwardSession:
        body = request.model_dump(mode="json", exclude_none=True, exclude_unset=True)
        _validators["CreateForwardSession"].validate(body)
        return await self._request(monitor, "POST", body=body)

    async def read(self, monitor: str) -> ForwardSession:
        return await self._request(monitor, "GET")

    async def change_approval(self, monitor: str, approval: ForwardApproval) -> ForwardSession:
        body = approval.model_dump(mode="json", exclude_none=True, exclude_unset=True)
        _validators["ForwardApproval"].validate(body)
        return await self._request(monitor, "PATCH", body=body)

    async def pause(self, monitor: str) -> ForwardSession:
        return await self._request(monitor, "POST", "/pause")

    async def resume(self, monitor: str) -> ForwardSession:
        return await self._request(monitor, "POST", "/resume")

    async def stop(self, monitor: str) -> ForwardSession:
        return await self._request(monitor, "POST", "/stop")
