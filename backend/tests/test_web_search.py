import asyncio

import httpx
import pytest

from backend.core import settings
from backend.integrations import web_search


@pytest.mark.parametrize(('account', 'search_allowed'), [
    ({'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 3, 'paygo_limit': 0}, True),
    ({'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 1000, 'paygo_limit': 0}, False),
    ({'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 3, 'paygo_limit': 100}, False),
    ({'current_plan': 'Project', 'plan_limit': 4000, 'plan_usage': 3, 'paygo_limit': 0}, False),
    ({'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 3}, True),
    ({'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 3, 'paygo_limit': None}, True),
    ({'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 3, 'paygo_limit': True}, False),
])
def test_search_checks_free_account_before_search(monkeypatch, account, search_allowed):
    requests = []
    original_client = httpx.AsyncClient

    def handle(request):
        requests.append(request)
        if request.url.path == '/usage':
            return httpx.Response(200, json={'account': account})
        return httpx.Response(200, json={'results': [
            {'title': '結果', 'url': 'https://example.com/article', 'content': '本文'},
            {'title': '不正', 'url': 'javascript:alert(1)', 'content': '本文'},
        ]})

    monkeypatch.setattr(settings, 'TAVILY_API_KEY', 'test-key')
    monkeypatch.setattr(web_search.httpx, 'AsyncClient', lambda **kwargs: original_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    result = asyncio.run(web_search.search_web({'query': '最新の天気'}))
    assert result['ok'] is search_allowed
    assert [request.url.path for request in requests] == (['/usage', '/search'] if search_allowed else ['/usage'])
    if search_allowed:
        assert result['results'] == [{'title': '結果', 'url': 'https://example.com/article', 'content': '本文'}]
        assert b'"search_depth":"basic"' in requests[1].content


def test_search_without_key_or_with_sensitive_query_does_not_connect(monkeypatch):
    monkeypatch.setattr(settings, 'TAVILY_API_KEY', '')
    assert not asyncio.run(web_search.search_web({'query': '天気'}))['ok']
    monkeypatch.setattr(settings, 'TAVILY_API_KEY', 'test-key')
    result = asyncio.run(web_search.search_web({'query': 'APIキー: private-value'}))
    assert not result['ok']
    assert '認証情報' in result['error']


def test_search_reports_usage_service_failure(monkeypatch):
    original_client = httpx.AsyncClient
    monkeypatch.setattr(settings, 'TAVILY_API_KEY', 'test-key')
    monkeypatch.setattr(web_search.httpx, 'AsyncClient', lambda **kwargs: original_client(
        transport=httpx.MockTransport(lambda request: httpx.Response(503)), **kwargs,
    ))
    result = asyncio.run(web_search.search_web({'query': '天気'}))
    assert not result['ok']
    assert '失敗' in result['error']


@pytest.mark.parametrize(('account', 'reason'), [
    ({'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 3, 'paygo_limit': 'unknown'}, '従量課金上限が0以外または不正'),
    ({'current_plan': 'Researcher', 'plan_limit': 1000, 'plan_usage': 3, 'paygo_limit': 10}, '従量課金上限が0以外または不正'),
    ({'current_plan': 'Other', 'plan_limit': 1000, 'plan_usage': 3, 'paygo_limit': 0}, '無料プラン名'),
    ({'current_plan': 'Researcher', 'plan_limit': None, 'plan_usage': None, 'paygo_limit': 0}, '無料枠の上限、無料枠の使用量'),
])
def test_search_reports_which_free_plan_check_failed(monkeypatch, account, reason):
    original_client = httpx.AsyncClient
    monkeypatch.setattr(settings, 'TAVILY_API_KEY', 'test-key')
    monkeypatch.setattr(web_search.httpx, 'AsyncClient', lambda **kwargs: original_client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'account': account})), **kwargs,
    ))
    result = asyncio.run(web_search.search_web({'query': '天気'}))
    assert not result['ok']
    assert reason in result['error']
