import asyncio
import json
import httpx
import pytest
from pydantic import ValidationError
from epoch_sdk.catalogue import CatalogueClient
from epoch_sdk.discovery_types import DiscoveryQuery, Provider
from epoch_sdk.discovery_types import UniverseBinding
from epoch_sdk.catalogue import native_universe_screen


def test_universe_binding_preserves_native_integer_and_recursive_boolean_wire():
    binding=UniverseBinding.model_validate({
        "format":"epoch-universe-binding-v1","universe_ref":"universe:"+"a"*64,"generation":"v1",
        "ids":["AAPL-Stocks"],
        "screen":{"all_of":[{"ids":["AAPL-Stocks"]},{"asset_class":["Stocks"],"ipo_shares_min":"9007199254740993"}],"max_assets":20000},
        "definition":{"screen":{"ids":["AAPL-Stocks"]}},
        "selection":{"selection_semantics":"StaticCatalog","requires_point_in_time_gate":False,"point_in_time_indexes":[]},
    })
    source=native_universe_screen(binding)
    wire=source.model_dump(mode="json",by_alias=True,exclude_none=True)
    assert type(wire["max_assets"]) is int and wire["max_assets"]==20000
    assert wire["any_of"]==[]
    assert wire["all_of"][0]["all_of"]==wire["all_of"][0]["any_of"]==[]
    assert wire["all_of"][1]["ipo_shares_min"]==9007199254740993


def test_platform_request_and_closed_response():
    async def run():
        seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"format":"epoch-search-v4","session_id":"search:test","needs":[],"candidates":[],"saved":[],"omitted":0})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = CatalogueClient("https://api.example.test", "token", http=http)
            result = await client.search_dataset([DiscoveryQuery(id="one", query="electricity", mode="discover")])
            assert result.format == "epoch-search-v4"
            assert seen[0].url.path == "/api/v1/discovery/datasets/search"
            assert seen[0].headers["authorization"] == "Bearer token"
            assert b'"budget":40000' in seen[0].content
    asyncio.run(run())


def test_response_bound_and_origin():
    with pytest.raises(ValueError):
        CatalogueClient("http://external.example", "token")
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"x"*40001))) as http:
            client = CatalogueClient("https://api.example.test", "token", http=http)
            with pytest.raises(ValueError, match="exceeds"):
                await client.search_dataset([DiscoveryQuery(id="one", query="x", mode="exact")])
    asyncio.run(run())


def test_scope_issue_is_preserved_as_incomplete_without_fabricated_candidates():
    async def run():
        issue = {"code": "filter_conflict", "field": "exchanges", "requested": ["CME"],
                 "available": ["GBLX"], "source_ids": ["ES-Futures"]}
        body = {"format": "epoch-search-v4", "session_id": "search:scope",
                "needs": [{"id": "es", "status": "incomplete", "candidates": [],
                           "next_cursor": None, "completeness": "complete", "scope_issues": [issue]}],
                "candidates": [], "saved": [], "omitted": 0}
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))) as http:
            client = CatalogueClient("https://api.example.test", "token", http=http)
            result = await client.search_dataset([DiscoveryQuery(id="es", query="ES", mode="exact")])
            assert result.needs[0].status == "incomplete"
            assert result.needs[0].scope_issues[0].available == ["GBLX"]
            assert result.candidates == []
    asyncio.run(run())


def test_dataset_search_waits_longer_than_other_catalogue_calls():
    async def run():
        seen = {}
        def handler(request):
            seen[request.url.path] = request.extensions["timeout"]["read"]
            if request.url.path.endswith("/datasets/search"):
                return httpx.Response(200, json={"format":"epoch-search-v4","session_id":"search:test","needs":[],"candidates":[],"saved":[],"omitted":0})
            return httpx.Response(404, json={"error":"missing"})
        client = CatalogueClient("https://api.example.test", "token", transport=httpx.MockTransport(handler))
        try:
            await client.search_dataset([DiscoveryQuery(id="one", query="electricity", mode="discover")])
            with pytest.raises(httpx.HTTPStatusError):
                await client.selection("selection:missing")
        finally:
            await client.aclose()
        assert seen["/api/v1/discovery/datasets/search"] == 130.0
        assert seen["/api/v1/discovery/selections/selection:missing"] == 35.0
    asyncio.run(run())


def test_fred_series_and_provider_filter_are_accepted():
    async def run():
        sent = []
        coverage = {"vendor": {"start": "1996-12-31", "end": "2026-12-18"}, "accepted": None}
        body = {"format": "epoch-search-v4", "session_id": "search:spread",
                "needs": [{"id": "spread", "status": "ok", "candidates": ["FRED:BAMLH0A0HYM2", "USURTOT"],
                           "next_cursor": None, "completeness": "complete"}],
                "candidates": [
                    {"id": "FRED:BAMLH0A0HYM2", "source_id": "BAMLH0A0HYM2", "provider": "FRED",
                     "kind": "series", "name": "ICE BofA US High Yield Index Option-Adjusted Spread",
                     "identifiers": [{"scheme": "fred", "value": "BAMLH0A0HYM2"},
                                     {"scheme": "te_series", "value": "fred:BAMLH0A0HYM2"}],
                     "product": None, "coverage": coverage, "detail": "compact"},
                    {"id": "USURTOT", "source_id": "USURTOT", "provider": "TradingEconomics",
                     "kind": "series", "name": "United States Unemployment Rate", "identifiers": [],
                     "product": None, "coverage": coverage, "detail": "compact"}],
                "saved": [], "omitted": 0}
        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json=body)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = CatalogueClient("https://api.example.test", "token", http=http)
            query = DiscoveryQuery.model_validate({"id": "spread", "query": "US high yield spread",
                                                   "mode": "discover", "filters": {"providers": ["FRED"]}})
            result = await client.search_dataset([query])
        assert sent[0]["requests"][0]["filters"] == {"providers": ["FRED"]}
        assert [item.provider for item in result.candidates] == [Provider.FRED, Provider.TradingEconomics]
        assert result.model_dump(mode="json", exclude_unset=True) == body
    asyncio.run(run())


def test_unknown_provider_is_still_rejected():
    with pytest.raises(ValidationError):
        DiscoveryQuery.model_validate({"id": "one", "query": "x", "mode": "exact",
                                       "filters": {"providers": ["Fred"]}})
