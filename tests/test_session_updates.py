from conftest import running_client, run_chat
import asyncio
import os

import httpx
import pytest

from conftest import DEMO
from repopilot.server import create_app
from repopilot.session_updates import SessionUpdates
from repopilot.store import Store


async def test_committed_changes_include_citations_and_page_new_messages(tmp_path, offline_agent, monkeypatch):
    monkeypatch.setenv("SESSION_REDIS_URL", "")
    store = Store(tmp_path / "sessions.db")
    try:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])["id"]
        sid = store.default_session(repo)["id"]
        other = store.create_session(repo, "other")["id"]
        app = create_app(store=store, agent=offline_agent)
        async with running_client(transport=httpx.ASGITransport(app=app), base_url="http://localhost:3211") as client:
            uri = "/api/sessions/updates"
            params = dict(repo=repo, session=sid, revision=0, after=0)
            waiting = asyncio.create_task(client.get(uri, params=params))
            await asyncio.sleep(0.05)
            payload = dict(repo=repo, sessionId=sid, question="安装启动")
            msg = (await run_chat(client, payload)).json()
            batch = (await asyncio.wait_for(waiting, 5)).json()
            assert batch["revision"] == 1 and batch["history"] == [msg] and msg["sources"]
            await run_chat(client, stream=True, payload={**payload, "question":"另一个问题"})
            store.add_chat(repo, {"question": "private-other"}, other)
            for i in range(25):
                store.add_chat(repo, {"question": str(i)}, sid)
            params.update(revision=1, after=msg["id"])
            page = (await client.get(uri, params=params)).json()
            assert page["more"] and page["history"][0]["id"] > msg["id"]
            params["after"] = page["history"][-1]["id"]
            tail = (await client.get(uri, params=params)).json()
            assert tail["revision"] == 27 and not tail["more"]
            combined = {m["id"]:m for m in page["history"] + tail["history"]}
            assert len(combined) == 26 and all(m["sessionId"] == sid for m in combined.values())
            assert (await client.get(uri, params={**params,"repo":"elsewhere"})).status_code == 404
            assert (await client.get(uri, params={**params,"after":-1})).status_code == 400
    finally:
        store.close()



async def test_redis_session_notification_wakes_other_instance():
    url = os.getenv("REPOPILOT_TEST_REDIS_URL")
    if not url:
        pytest.skip("set REPOPILOT_TEST_REDIS_URL to test Redis delivery")
    from uuid import uuid4
    sid = str(uuid4())
    sender, receiver = SessionUpdates(url), SessionUpdates(url)
    good = False
    try:
        subscribed = asyncio.Event()
        checks = 0
        def changes():
            nonlocal checks
            checks += 1
            if checks == 2:
                subscribed.set()
            return "ready" if good else None
        waiting = asyncio.create_task(receiver.wait(sid, changes, timeout=5))
        await asyncio.wait_for(subscribed.wait(), 2)
        await sender.publish("another-" + sid)
        await asyncio.sleep(0.1)
        assert not waiting.done()
        good = True
        await sender.publish(sid)
        assert await asyncio.wait_for(waiting, 1) == "ready"
    finally:
        await sender.close()
        await receiver.close()
