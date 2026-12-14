"""Direct SDK data-contract checks; the retired composable MCP is not mounted."""
import asyncio
import json
from copy import deepcopy
from pathlib import Path
import httpx
import pytest
from pydantic import TypeAdapter, ValidationError
from stratifyx import AsyncStratifyX
from stratifyx.core.api_error import ApiError
from epoch_sdk.datasets import DatasetClient
from epoch_sdk.catalogue import CatalogueClient, CatalogueHTTPError
from epoch_sdk.catalogue_types import CatalogueScreenRequest
from epoch_sdk.discovery_types import AssetPredicate, DiscoveryQuery, ScreenInput1
FIXTURES=Path(__file__).parent/'fixtures/dataset_search'
QUERY={"id":"company","query":"Apple","mode":"discover"}
def fixture(name):return json.loads((FIXTURES/(name+'.response.json')).read_text())

def malformed_inputs():
    for name, values in {
        'candidate_limit': (True, 1.0, '2', 0, 26),
    }.items():
        for value in values:
            yield 'search', {'requests': [QUERY], name: value}
    for name, values in {
        'saved_limit': (None, True, 1.0, '2', 0, 101),
        'include_saved': (None, 0, 1, 'true', 'false'),
        'include_details': (None, 0, 1, 'true', 'false'),
        'source_ids': (False, '', 'cash_flow', 0),
    }.items():
        for value in values:
            yield 'catalog', {name: value}
    vintage = {
        'request_id': 'macro',
        'subjects': [{'kind': 'macro_concept', 'concept': 'Real US GDP'}],
        'datasets': [{'category': 'MacrobondVintageData',
                      'selectors': {'kind': 'vintage', 'revision': 'NthFromLast', 'nth': 2}}],
    }
    for name, values in {
        'nth': (True, 1.0, '2'), 'full_tape': (0, 1, 'true', 'false'),
    }.items():
        for value in values:
            query = deepcopy(vintage)
            query['datasets'][0]['selectors'][name] = value
            yield 'search', {'requests': [query]}
    for name in ('include_discontinued', 'must_have_revisions'):
        for value in (0, 1, 'false', 'true'):
            query = deepcopy(vintage)
            query['subjects'][0]['macrobond'] = {
                'category': [], 'currency': [], 'data_type': [], 'exchange': [],
                'frequency': [], 'klass': [], name: value,
            }
            yield 'search', {'requests': [query]}
    for name, values in {
        'ipo_shares_min': (True, 1.0, 2), 'ipo_shares_max': (True, 1.0, 2),
        'max_assets': (True, 1.0, '2'),
        'ipo_price_min': (True, '2', float('inf'), float('-inf'), float('nan')),
        'ipo_price_max': (True, '2', float('inf'), float('-inf'), float('nan')),
        'ipo_market_cap_min': (True, '2', float('inf'), float('-inf'), float('nan')),
        'ipo_market_cap_max': (True, '2', float('inf'), float('-inf'), float('nan')),
    }.items():
        for value in values:
            screen = {'all_of': [], 'any_of': [], name: value}
            # A nested "not" exercises the foreign recursive request component.
            yield 'screen', {'request': {'kind': 'screen', 'screen': {
                'all_of': [], 'any_of': [], 'not': screen,
            }}}
    for request in ({'kind': 'saved', 'universe_ref': 'owned-cohort'},
                    {'kind': 'screen', 'screen': {'all_of': [], 'any_of': []}}):
        for name in ('current_cap_min_exclusive', 'current_cap_max_exclusive'):
            for value in (True, '2', float('inf'), float('-inf'), float('nan')):
                yield 'screen', {'request': {**request, name: value}}

@pytest.mark.parametrize('route,arguments',[(route,args) for route,args in malformed_inputs() if route!='search'])
def test_existing_catalogue_and_screen_reject_coercion_before_transport(route,arguments):
    async def run():
        def denied(_):pytest.fail('Invalid input reached transport')
        async with httpx.AsyncClient(transport=httpx.MockTransport(denied)) as http:
            client=DatasetClient();client.backend=AsyncStratifyX(base_url='https://backend.invalid',token='fixture',httpx_client=http);client.catalogue=CatalogueClient('https://platform.invalid','fixture',http=http)
            with pytest.raises(ValidationError):
                if route=='catalog':await client.dataset_catalog(**arguments)
                else:await client.screen_assets(**arguments)
    asyncio.run(run())

@pytest.mark.parametrize('limit',[None,0,11,100,True,1.0,1.5,'10'])
def test_historical_metadata_page_bound_is_enforced_before_transport(limit):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _:pytest.fail('Invalid page reached transport'))) as http:
            client=DatasetClient();client.backend=AsyncStratifyX(base_url='https://backend.invalid',token='fixture',httpx_client=http);client.catalogue=CatalogueClient('https://platform.invalid','fixture',http=http)
            with pytest.raises(ValueError):await client.read_dataset_search('old-result',limit=limit)
    asyncio.run(run())

@pytest.mark.parametrize('operation',['catalog','screen'])
@pytest.mark.parametrize('status',[400,401,403,404,409,410,413,422,429,502,503,504])
def test_native_metadata_failures_are_not_retried(operation,status):
    async def run():
        calls=[]
        def fail(request):calls.append(request);return httpx.Response(status,json={'error':'ServiceUnavailable','message':'Explicit failure','timestamp':'2026-11-17T00:00:00Z'})
        async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http:
            client=DatasetClient();client.backend=AsyncStratifyX(base_url='https://backend.invalid',token='fixture',httpx_client=http);client.catalogue=CatalogueClient('https://platform.invalid','fixture',http=http)
            with pytest.raises((ApiError,CatalogueHTTPError)):
                if operation=='catalog':await client.dataset_catalog()
                else:await client.screen_assets({'kind':'saved','universe_ref':'owned-cohort'})
        assert len(calls)==1
    asyncio.run(run())

@pytest.mark.parametrize('typed_negation', [False, True])
def test_screen_keeps_the_complete_native_membership_definition(typed_negation):
    async def run():
        native={'format':'epoch-universe-v1','universe_ref':'universe:'+'a'*64,'generation':'v1','created_at':'2026-11-17T00:00:00Z','status':'ready','asset_count':2,'matched':2,'definition':{'screen':{'ids':['AAPL-Stocks','MSFT-Stocks']}},'selection':{'selection_semantics':'StaticCatalog','requires_point_in_time_gate':False,'point_in_time_indexes':[]},'sample':[],'facets':{},'excluded_count':0,'exclusions':[]};calls=[]
        request={'kind':'saved','universe_ref':'owned-cohort'}
        if typed_negation:
            screen=AssetPredicate(asset_class=['Stocks']).model_copy(update={'not_':AssetPredicate(industry=['Shell_Companies'])})
            request=ScreenInput1(kind='screen',screen=screen)
        def handle(message):
            calls.append(message);assert message.url.host=='platform.invalid';assert message.url.path.endswith('/assets/screen')
            if typed_negation:
                assert json.loads(message.content)['screen']['not']=={'industry':['Shell_Companies']}
                assert 'not_' not in json.loads(message.content)['screen']
            return httpx.Response(200,json=native)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client=DatasetClient();client.backend=AsyncStratifyX(base_url='https://backend.invalid',token='fixture',httpx_client=http);client.catalogue=CatalogueClient('https://platform.invalid','fixture',http=http)
            result=await client.screen_assets(request)
            assert result.model_dump(mode='json',by_alias=True,exclude_unset=True)==native
        assert len(calls)==1
    asyncio.run(run())


def test_typed_catalogue_screen_validates_index_choices_by_mode():
    requests = TypeAdapter(CatalogueScreenRequest)
    def current(name):
        return {"kind": "screen", "screen": {"index": [name], "index_membership_mode": "CurrentSnapshot"}}

    def historical(name):
        return {
            "kind": "screen",
            "screen": {"all_of": [{"index": [name]}], "index_membership_mode": "PointInTime"},
            "membership_window": {"from": "2024-01-01", "to": "2025-12-31"},
        }

    for body in (current("DOWJONES30"), current("RUSSELL1000"), historical("DOWJONES30")):
        request = requests.validate_python(body)
        assert request.model_dump(mode="json", by_alias=True, exclude_none=True) == body

    for body in (
        current("Dow 30"), current("DJIA30"), historical("RUSSELL1000"),
        {"kind": "screen", "screen": historical("DOWJONES30")["screen"]},
        {"kind": "screen", "screen": {"any_of": [{"index": ["DOWJONES30"]}]}},
    ):
        with pytest.raises(ValidationError):
            requests.validate_python(body)


def test_typed_dow_screen_reaches_the_existing_platform_route():
    async def run():
        captured = []
        native = {
            "format": "epoch-universe-v1", "universe_ref": "universe:" + "a" * 64,
            "generation": "v1", "created_at": "2026-11-17T00:00:00Z", "status": "ready",
            "asset_count": 1, "matched": 1,
            "definition": {"screen": {"index": ["DJIA30"], "index_membership_mode": "CurrentSnapshot"}},
            "selection": {
                "selection_semantics": "StaticCatalog", "requires_point_in_time_gate": False,
                "point_in_time_indexes": [],
            },
            "sample": [], "facets": {}, "excluded_count": 0, "exclusions": [],
        }
        def respond(message):
            assert message.url.path == "/api/v1/discovery/assets/screen"
            captured.append(json.loads(message.content))
            return httpx.Response(200, json=native)

        body = {
            "kind": "screen",
            "screen": {"index": ["DOWJONES30"], "index_membership_mode": "CurrentSnapshot"},
        }
        request = TypeAdapter(CatalogueScreenRequest).validate_python(body)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = DatasetClient()
            client.catalogue = CatalogueClient("https://platform.invalid", "fixture", http=http)
            assert (await client.screen_assets(request)).asset_count == 1
            assert (await client.catalogue.screen_assets(request)).asset_count == 1
        assert captured == [body, body]

    asyncio.run(run())


def test_application_convenience_client_dispatches_search_to_platform_only():
    async def run():
        response={'format':'epoch-search-v4','session_id':'search:test','needs':[],'candidates':[],'saved':[],'omitted':0};calls=[]
        def handle(request):calls.append(request);assert request.url.host=='platform.invalid';return httpx.Response(200,json=response)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client=DatasetClient();client.catalogue=CatalogueClient('https://platform.invalid','fixture',http=http)
            result=await client.search_dataset([DiscoveryQuery.model_validate(QUERY)])
            assert result.format=='epoch-search-v4'
        assert len(calls)==1
    asyncio.run(run())


def test_screen_reads_a_large_echoed_definition_with_a_response_bound():
    asset_ids = [f"SEC_{index:064x}-Stocks" for index in range(1201)]
    native = {
        "format": "epoch-universe-v1",
        "universe_ref": "universe:" + "a" * 64,
        "generation": "fixture",
        "created_at": "2026-12-05T00:00:00Z",
        "status": "ready",
        "asset_count": len(asset_ids),
        "matched": len(asset_ids),
        "definition": {"screen": {"ids": asset_ids}},
        "selection": {
            "selection_semantics": "StaticCatalog",
            "requires_point_in_time_gate": False,
            "point_in_time_indexes": [],
        },
        "sample": [],
        "facets": {},
        "excluded_count": 0,
        "exclusions": [],
    }
    assert len(json.dumps(native).encode()) > 40_000

    async def run():
        def handle(request):
            if json.loads(request.content)["kind"] == "saved":
                return httpx.Response(200, headers={"Content-Length": str(8 * 1024 * 1024 + 1)})
            return httpx.Response(200, json=native)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as transport:
            client = CatalogueClient("https://platform.invalid", "fixture", http=transport)
            result = await client.screen_assets({"kind": "screen", "screen": {"ids": asset_ids}})
            assert result.model_dump(mode="json", by_alias=True, exclude_unset=True) == native
            with pytest.raises(ValueError, match="Catalogue response exceeds the response bound"):
                await client.screen_assets({"kind": "saved", "universe_ref": native["universe_ref"]})

    asyncio.run(run())

@pytest.mark.parametrize('limit',[False,True,0,26,1.0,'2'])
def test_search_does_not_coerce_an_invalid_limit(limit):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _:pytest.fail('Invalid limit reached Platform'))) as http:
            client=DatasetClient();client.catalogue=CatalogueClient('https://platform.invalid','fixture',http=http)
            with pytest.raises(ValueError):await client.search_dataset([DiscoveryQuery.model_validate(QUERY)],candidate_limit=limit)
    asyncio.run(run())

@pytest.mark.parametrize('value',['false',0,1,None])
def test_query_semantic_mode_is_a_real_boolean(value):
    with pytest.raises(ValidationError):DiscoveryQuery.model_validate({**QUERY,'semantic':value}) if value is not None else DiscoveryQuery.model_validate({**QUERY,'invented':value})
