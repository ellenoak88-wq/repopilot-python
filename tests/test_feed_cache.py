"""Real Redis integration; optional repeatable /api/discover benchmark (see README)."""
import json
import math
import os
import socket
import time
import uuid
from collections import Counter
from contextlib import AsyncExitStack, closing
from contextvars import ContextVar
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from repopilot.database import Postgres
from repopilot.discovery import TTL, DiscoveryService
from repopilot.feed_cache import FeedCache
from conftest import DEMO
from repopilot.server import create_app
from repopilot.store import Store
from test_postgres import pg as pg


def upstream(request):
    return httpx.Response(200, json={'items': [dict(full_name=name, private=False,
        description='Example project', stargazers_count=2000, language='Python') for name in
        ['demo/fieldnotes'] + [f'owner/project-{n}' for n in range(29)]]})


@pytest.fixture
async def cache():
    url = os.getenv('REPOPILOT_TEST_REDIS_URL')
    if not url:
        pytest.skip('set REPOPILOT_TEST_REDIS_URL to test against Redis')
    cache = FeedCache(url, prefix='repopilot:test:' + uuid.uuid4().hex + ':')
    try:
        yield cache
    finally:
        async for key in cache.client.scan_iter(match=cache.prefix + '*'):
            await cache.client.delete(key)
        await cache.close()


async def test_feed_hot_copy(pg, cache):
    now = [10000.0]
    key = cache.prefix + json.dumps(['popular', '', 'daily', ''])
    calls = []
    def fetch(request):
        calls.append(request)
        return upstream(request)
    with closing(Store()) as store:
        service = DiscoveryService(store, transport=httpx.MockTransport(fetch), clock=lambda: now[0], cache=cache)
        async def get(**kw):
            return await service.get(source='popular', **kw)
        first = await get()
        assert not first['cached'] and 0 < await cache.client.ttl(key) <= TTL
        store.save_repository(DEMO['meta'], DEMO['files'])
        with patch.object(store.db, 'execute', wraps=store.db.execute) as sql:
            hit = await get(since='weekly')  # Popular ignores the period.
            assert hit['items'][0]['importedId'] == 'demo/fieldnotes' and hit['cached']
            assert [c.args[0] for c in sql.call_args_list] == ['SELECT id FROM repositories']
        assert 'importedId' not in json.loads(await cache.client.get(key))['items'][0]
        assert (await get(refresh=True))['warning'] and len(calls) == 1
        now[0] += 100
        await cache.client.set(key, 'broken')
        assert (await get())['fetchedAt'] == first['fetchedAt']
        assert 0 < await cache.client.ttl(key) <= TTL - 100
        old_copy = await cache.client.get(key)
        refreshed = await get(refresh=True)
        assert not refreshed['cached'] and len(calls) == 2
        await cache.client.set(key, old_copy)  # Redis returns with a copy predating the refresh.
        assert (await get())['fetchedAt'] == refreshed['fetchedAt']
        assert (await get(language='Go'))['language'] == 'Go' and len(calls) == 3


async def test_disconnected_redis_and_github_timeout(pg, monkeypatch):
    # Keep the port reserved but not listening: a real TCP connection gets refused.
    with socket.socket() as sock, closing(Store()) as store:
        sock.bind(('127.0.0.1', 0))
        first = await DiscoveryService(store, transport=httpx.MockTransport(upstream), clock=lambda: 1000).get(source='popular')
        monkeypatch.setenv('DISCOVERY_REDIS_URL', f'redis://127.0.0.1:{sock.getsockname()[1]}/0')
        def timeout(request):
            raise httpx.ReadTimeout('simulated upstream timeout', request=request)
        app = create_app(store=store, discovery_transport=httpx.MockTransport(timeout))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:3211') as client:
            response = await client.get('/api/discover?source=popular')
            feed = response.json()
            assert response.status_code == 200 and feed['cached'] and feed['stale'] and 'GitHub' in feed['warning']
            assert feed['items'] == first['items'] and feed['fetchedAt'] == first['fetchedAt']
            assert (await client.get('/api/discover?source=popular&language=Go')).status_code == 503


async def test_benchmark(pg, cache, monkeypatch):
    output = os.getenv('REPOPILOT_DISCOVERY_BENCH_REPORT')
    if not output:
        pytest.skip('opt-in benchmark')
    samples = 300
    metrics = {mode: {'ms': [], 'sql': Counter()} for mode in ('postgres', 'redis')}
    with closing(Store()) as store:
        clients = {}
        async with AsyncExitStack() as stack:
            for mode in metrics:
                monkeypatch.setenv('DISCOVERY_REDIS_URL', os.environ['REPOPILOT_TEST_REDIS_URL'] if mode == 'redis' else '')
                with patch('repopilot.server.FeedCache', return_value=cache):
                    app = create_app(store=store, discovery_transport=httpx.MockTransport(upstream))
                await stack.enter_async_context(app.router.lifespan_context(app))
                clients[mode] = await stack.enter_async_context(httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:3211'))
            route = '/api/discover?source=popular'
            baseline = (await clients['postgres'].get(route)).json()['items']
            for client in clients.values():
                for _ in range(10):
                    assert (await client.get(route)).json()['items'] == baseline
            assert isinstance(store.db, Postgres)
            execute = store.db.execute
            request_mode = ContextVar('benchmark_request_mode', default=None)
            def count(query, args=()):
                if active_mode := request_mode.get():
                    metrics[active_mode]['sql'][query] += 1
                return execute(query, args)
            with patch.object(store.db, 'execute', new=count):
                for n in range(samples):
                    for mode in (('postgres','redis') if n % 2 == 0 else ('redis','postgres')):
                        start = time.perf_counter_ns()
                        token = request_mode.set(mode)
                        try:
                            response = await clients[mode].get(route)
                        finally:
                            request_mode.reset(token)
                        metrics[mode]['ms'].append((time.perf_counter_ns()-start)/1e6)
                        assert response.status_code == 200 and response.json()['items'] == baseline
    result = {'route': route, 'samples_per_mode': samples, 'items': len(baseline), 'concurrency': 1,
              'method': 'Warm in-process ASGI HTTP; real local Docker PostgreSQL and Redis; fixed GitHub response; alternating order.'}
    for mode, data in metrics.items():
        result[mode] = {'p95_ms': round(sorted(data['ms'])[math.ceil(samples*.95)-1], 3), 'sql': dict(data['sql'])}
    assert sum(metrics['postgres']['sql'].values()) == 2*samples and sum(metrics['redis']['sql'].values()) == samples
    Path(output).write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
