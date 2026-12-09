import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from email.utils import formatdate
from types import SimpleNamespace
import uuid

import httpx
import pytest

from conftest import DEMO, investigation_calls, provider_reply
from repopilot import model_resilience as policy
from repopilot.agent import ask_agent
from repopilot.chat_runs import ChatRuns
from repopilot.server import create_app
from repopilot.store import Store
from test_postgres import pg


CONFIG = {"base": "https://model.test", "key": "fixture", "model": "gpt-4.1-mini"}


@pytest.mark.parametrize("status", [400, 422])
async def test_request_error_exposes_identifiers_without_echoing_upstream_text(status):
    data = {"code": "empty_array", "param": "messages[11].tool_calls", "message": "private text about tool_choice"}
    with pytest.raises(policy.ProviderRequestError) as error:
        await policy.check_response(httpx.Response(status, json={"error": data}))
    assert f"HTTP {status}" in str(error.value) and "empty_array" in str(error.value)
    assert "messages[11].tool_calls" in str(error.value) and "private" not in str(error.value)
    assert not error.value.tool_choice_error
    with pytest.raises(policy.ProviderRequestError) as hidden:
        await policy.check_response(httpx.Response(status, json={"error": {"code": "secret", "param": "messages.secret"}}))
    assert "secret" not in str(hidden.value)


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]

    async def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr(policy, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(policy, "asyncio", SimpleNamespace(sleep=advance))
    monkeypatch.setattr(policy.random, "uniform", lambda *args: 0)
    return now


async def test_run_budget_survives_replay_and_spans_model_rounds(clock):
    circuits = policy.ModelCircuits()
    events, replies = [], iter([429, 200, 503, 503])
    calls = []
    async def provider():
        calls.append(clock[0])
        await policy.check_response(httpx.Response(next(replies), json={}))
        return "ok"

    first = policy.ChatRetry(CONFIG, circuits)
    assert await first.run(provider, events.append, None) == "ok"
    resumed = policy.ChatRetry(CONFIG, circuits, prior=events.copy())
    with pytest.raises(policy.ModelUnavailable, match="2 次"):
        await resumed.run(provider, events.append, None)
    assert calls == [1000, 1002, 1002, 1006]
    assert [e["attempt"] for e in events if e["type"] == "retry-wait"] == [1, 2]


async def test_long_cooldown_quota_isolation_and_hard_billing_error(clock):
    circuits = policy.ModelCircuits()
    retry = policy.ChatRetry(CONFIG, circuits)
    async def throttled():
        await policy.check_response(httpx.Response(429, headers={"Retry-After": formatdate(1060, usegmt=True)}))
    with pytest.raises(policy.ModelUnavailable, match="60 秒"):
        await retry.run(throttled, pytest.fail, None)
    with pytest.raises(policy.ModelUnavailable) as blocked, retry.attempt():
        pytest.fail("contacted a cooling provider")
    assert blocked.value.delay == 60
    with policy.ChatRetry({**CONFIG, "key": "other"}, circuits).attempt():
        pass
    clock[0] += 60
    with pytest.raises(ValueError, match="额度已用尽"), retry.attempt():
        await policy.check_response(httpx.Response(429, json={"error": {"code": "insufficient_quota"}}))
    assert retry.count == 0


def verify_shared_circuit(first, second):
    first_retry = policy.ChatRetry(CONFIG, first)
    second_retry = policy.ChatRetry({**CONFIG, "key": "other"}, second)
    # An older in-flight success must not undo an open transition.
    with first_retry.attempt():
        for _ in range(policy.FAILURE_THRESHOLD):
            with pytest.raises(policy.TransientFailure), second_retry.attempt():
                raise policy.TransientFailure("503")
    with pytest.raises(policy.ModelUnavailable, match="冷却"), first_retry.attempt():
        pytest.fail("failed to open")
    for fails in (True, False):
        with second.edit(second_retry.endpoint) as (state, now):
            state.until = now - 1
        def blocked_attempt():
            with pytest.raises(policy.ModelUnavailable, match="验证恢复"), second_retry.attempt():
                pytest.fail("admitted a second probe")
        def probe():
            with first_retry.attempt(), ThreadPoolExecutor(1) as pool:
                pool.submit(blocked_attempt).result(timeout=3)
                if fails:
                    raise policy.TransientFailure("timeout")
        if fails:
            with pytest.raises(policy.TransientFailure):
                probe()
            with pytest.raises(policy.ModelUnavailable, match="冷却"), second_retry.attempt():
                pytest.fail("failed to reopen")
        else:
            probe()
    with second_retry.attempt(), first_retry.attempt():
        pass


def test_half_open_serializes_workers_and_ignores_stale_success(tmp_path):
    with closing(Store(tmp_path / "db")) as a, closing(Store(tmp_path / "db")) as b:
        ChatRuns(a)
        verify_shared_circuit(policy.ModelCircuits(a), policy.ModelCircuits(b))


def test_postgres_workers_share_single_probe(pg):
    with closing(Store()) as a, closing(Store()) as b:
        ChatRuns(a)
        verify_shared_circuit(policy.ModelCircuits(a), policy.ModelCircuits(b))


async def test_chat_cancel_during_backoff_prevents_second_call(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    started, calls = asyncio.Event(), []
    def provider(request):
        calls.append(request.url.path)
        started.set()
        return httpx.Response(429, json={})
    async def agent(**kwargs):
        return await ask_agent(**kwargs, transport=httpx.MockTransport(provider))
    with closing(Store(tmp_path / "chat")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])["id"]
        sid = store.default_session(repo)["id"]
        run_id = str(uuid.uuid4())
        payload = {"repo": repo, "sessionId": sid, "runId": run_id, "question": "如何启动？", "model": CONFIG["model"]}
        app = create_app(store=store, agent=agent, port=3211)
        runs = ChatRuns(store, initialize=False)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:3211") as client:
            assert (await client.post("/api/chat/runs", json=payload)).status_code == 202
            await asyncio.wait_for(started.wait(), 3)
            async with asyncio.timeout(1):
                while not runs.retry_events(run_id):
                    await asyncio.sleep(.01)
            assert runs.retry_events(run_id)[0]["type"] == "retry-wait"
            duplicate = await client.post("/api/chat/runs", json=payload)
            assert duplicate.status_code == 202 and duplicate.json()["id"] == run_id
            result = await client.post("/api/chat/run/action", json={**payload, "action": "stop"})
            assert result.json()["state"] == "cancelled"
            manual = await client.post("/api/chat/runs", json={**payload, "runId": str(uuid.uuid4())})
            assert manual.status_code == 429 and int(manual.headers["Retry-After"]) > 0
            await asyncio.sleep(2.5)
            assert len(calls) == 1 and not store.history(repo, sid)
            assert runs.events(run_id, 0)[-1]["state"] == "cancelled"


async def test_retry_completes_original_chat_once(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    file = DEMO["files"][0]
    replies = [httpx.Response(503), *(provider_reply(c) for c in investigation_calls(
        file["path"], file["content"].splitlines()[0], "已恢复"))]
    def provider(request):
        if not replies:
            return httpx.Response(200, json={"choices": [{"message": {"content": "已恢复 [S1]"}}]})
        return replies.pop(0)
    async def agent(**kwargs):
        return await ask_agent(**kwargs, transport=httpx.MockTransport(provider))
    with closing(Store(tmp_path / "recover")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])["id"]
        sid = store.default_session(repo)["id"]
        run_id = str(uuid.uuid4())
        app = create_app(store=store, agent=agent, port=3211,
                         compaction_transport=httpx.MockTransport(lambda _: httpx.Response(401)))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:3211") as client:
            started = await client.post("/api/chat/runs", json={"repo": repo, "sessionId": sid, "runId": run_id,
                "question": "如何启动？", "model": CONFIG["model"]})
            assert started.status_code == 202
            params = {"repo": repo, "session": sid, "run": run_id}
            response = await asyncio.wait_for(client.get("/api/chat/run/events", params=params), timeout=8)
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            assert [e["type"] for e in events if e["type"].startswith("retry-")] == [
                "retry-wait", "retry-start", "retry-end"]
            assert events[-1]["type"] == "done" and not replies
            history = store.history(repo, sid)
            assert len(history) == 1 and "已恢复" in history[0]["answer"]


async def test_partial_investigation_stream_stays_private_without_replay(clock):
    calls, events = [], []
    def provider(request):
        calls.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            'data: {"error":{"code":"rate_limit_exceeded"}}\n\n'))
    with pytest.raises(policy.InterruptedStream):
        await ask_agent(repo={"id": "demo", "sha": "test"}, files=[], question="问题", config=CONFIG,
                        transport=httpx.MockTransport(provider), on_event=events.append)
    assert len(calls) == 1
    assert [e["delta"] for e in events if e["type"] == "delta"] == []
    assert not any(e["type"] == "retry-wait" for e in events)
