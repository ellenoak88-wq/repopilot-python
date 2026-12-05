"""Regression coverage for public origin validation and shared foreground/background admission."""
import asyncio
from uuid import uuid4

import httpx
import pytest

from conftest import DEMO
from repopilot.server import create_app
from repopilot.site_access import allowed_request, public_site
from repopilot.store import Store


@pytest.mark.parametrize("value", ["http://agent.example", "https://agent.example/", "https://u@agent.example",
                                  "https://agent.example?x", "https://agent.example:0", "https://agent.example:65536"])
def test_invalid_public_origin(value):
    with pytest.raises(ValueError):
        public_site(value)


def test_proxy_and_local_origins_are_distinct():
    host = public_site("https://agent.example:8443")
    def allowed(authority, origin="", method="GET", path="/api/health"):
        return allowed_request(authority, origin, method, path, {"3211"}, host)

    assert allowed(host)
    assert allowed(host, "https://" + host, "POST", "/api/feedback")
    assert not allowed(host, method="POST")
    assert not allowed(host, "http://" + host)
    assert not allowed(host, path="/api/feedback/replay")
    assert not allowed("127.0.0.1:3211", "https://" + host)
    assert allowed("host.docker.internal:3211", path="/api/feedback/replay")
    assert not allowed("host.docker.internal:3211")


async def test_mixed_chat_admission_and_reuse(monkeypatch, offline_agent):
    """Keep foreground requests open so the test measures overlapping admission across all entry points."""
    monkeypatch.setenv("CHAT_MAX_CONCURRENT", "3")
    db = Store(":memory:")
    repo = db.save_repository(DEMO["meta"], DEMO["files"])["id"]
    sessions = [db.create_session(repo, str(i))["id"] for i in range(4)]
    bodies = [{"repo": repo, "sessionId": sid, "question": "README 启动", "runId": str(uuid4())} for sid in sessions]
    entered = asyncio.Event()
    finish = asyncio.Event()
    count = 0

    async def slow_agent(**kwargs):
        nonlocal count
        count += 1
        if count == 2:
            entered.set()
        await finish.wait()
        return await offline_agent(**kwargs)

    app = create_app(store=db, agent=slow_agent, port=3211)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:3211") as client:
            tasks = [asyncio.create_task(client.post(path, json=body)) for path, body in
                     zip(("/api/chat", "/api/chat/stream"), bodies[:2])]
            try:
                await asyncio.wait_for(entered.wait(), 4)
                assert (await client.post("/api/chat/runs", json=bodies[0])).status_code == 409
                assert (await client.post("/api/chat/runs", json=bodies[2])).status_code == 202
                assert (await client.post("/api/chat/runs", json=bodies[2])).status_code == 202
                assert (await client.post("/api/chat/runs", json=bodies[3])).status_code == 429
                assert (await client.post("/api/chat", json=bodies[3])).status_code == 429
                action = "/api/chat/run/action"
                assert (await client.post(action, json={**bodies[2], "action": "pause"})).json()["state"] == "paused"
                assert (await client.post("/api/chat/runs", json=bodies[3])).status_code == 202
                assert (await client.post(action, json={**bodies[2], "action": "resume"})).status_code == 429
                assert (await client.post(action, json={**bodies[3], "action": "stop"})).json()["state"] == "cancelled"
                assert (await client.post(action, json={**bodies[2], "action": "resume"})).json()["state"] == "queued"
                assert db.history(repo, sessions[3]) == []
            finally:
                finish.set()
                completed = await asyncio.gather(*tasks)
            assert all(r.status_code == 200 for r in completed)
            assert all(len(db.history(repo, sid)) == 1 for sid in sessions[:2])
            retry = {**bodies[3], "runId": str(uuid4())}
            assert (await client.post("/api/chat/runs", json=retry)).status_code == 202
    finally:
        db.close()
