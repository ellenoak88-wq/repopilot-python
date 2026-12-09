import asyncio
import json
import uuid

import httpx
import pytest

from conftest import DEMO
from repopilot.legacy_agent import ask_agent
from repopilot.chat_runs import ChatRuns, RunUnavailable
from repopilot.server import create_app
from repopilot.store import Store
from test_postgres import pg  # Conditional PostgreSQL integration fixture.


async def test_postgres_takeover_reuses_model_and_tools(pg, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    first, second = Store(), Store()
    first.save_repository(DEMO["meta"], DEMO["files"])
    repo = DEMO["meta"]["id"]
    sid = first.default_session(repo)["id"]
    uid = str(uuid.uuid4())
    payload = {"repo": repo, "sessionId": sid, "runId": uid, "question": "启动方式？", "model": "gpt-4.1-mini"}
    query = {"repo": repo, "session": sid, "run": uid}
    counts = {"plan": 0, "read": 0, "review": 0}
    reviewing = asyncio.Event()

    def call(name, args):
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
            {"id": name, "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
        ]}}]})

    def agent_for(owner):
        async def provider(request):
            packet = json.loads(request.content)
            if "tools" not in packet:
                return httpx.Response(200, json={"choices": [{"message": {"content": "已核对启动源码 [S1]"}}]})
            tools = [msg for msg in packet["messages"] if msg["role"] == "tool"]
            if not tools:
                counts["plan"] += 1
                return call("plan_search", {"facts": [{"fact": "启动", "terms": ["npm"], "glob": "README.md"}]})
            if len(tools) == 1:
                counts["read"] += 1
                return call("read_file", {"fact": 1, "path": "README.md", "start": 1, "end": 1})
            counts["review"] += 1
            if owner == "old":
                reviewing.set()
                await asyncio.Future()
            opened = json.loads(tools[-1]["content"])
            return call("review_facts", {"findings": [{"fact": 1, "finding": "已核对启动源码", "evidence": [
                {"source": opened["id"], "startLine": 1, "endLine": 1}
            ]}]})

        async def agent(**kwargs):
            return await ask_agent(**kwargs, transport=httpx.MockTransport(provider))
        return agent

    async def wiki_author(*args, **kwargs):
        return {}

    compact = httpx.MockTransport(lambda _: httpx.Response(503))
    a = create_app(store=first, agent=agent_for("old"), wiki_author=wiki_author, compaction_transport=compact, port=3211)
    b = create_app(store=second, agent=agent_for("new"), wiki_author=wiki_author, compaction_transport=compact, port=3211)
    runs = ChatRuns(second, initialize=False)
    base = "http://127.0.0.1:3211"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url=base) as client:
            async with a.router.lifespan_context(a):
                assert (await client.post("/api/chat/runs", json=payload)).status_code == 202
                await asyncio.wait_for(reviewing.wait(), 6)
        old = runs.row(uid)
        assert [name for name, _ in runs.steps(uid)] == ["context:0", "model:0", "tool:0:plan_search",
                                                       "context:1", "model:1", "tool:1:read_file", "context:2"]
        # Accelerate lease expiry without waiting for the real timeout.
        second.db.execute("UPDATE chat_runs SET lease_until=0,dispatch_after=0 WHERE id=?", (uid,))
        async with b.router.lifespan_context(b), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=b), base_url=base) as client:
            response = await asyncio.wait_for(client.get("/api/chat/run/events", params=query), 6)
            frames = [json.loads(frame[6:]) for frame in response.text.split("\n\n") if frame.startswith("data: ")]
            assert [event["seq"] for event in frames] == list(range(1, len(frames) + 1))
            assert sum(event["type"] == "source" for event in frames) == 1
            assert frames[-1]["type"] == "done"
            assert "已核对启动源码" in frames[-1]["result"]["answer"]
            with pytest.raises(RunUnavailable):
                runs.checkpoint(uid, old["epoch"], 4, "late", {}, [])
            assert counts == {"plan": 1, "read": 1, "review": 2}
            assert len(second.history(repo, sid)) == 1
    finally:
        first.close()
        second.close()



async def test_expired_owner_cannot_write_to_the_reclaimed_run(pg):
    from repopilot.chat_runs import RunConflict

    a, b = Store(), Store()
    try:
        data = a.save_repository(DEMO["meta"], DEMO["files"])
        repo = data["id"]
        session = a.default_session(repo)["id"]
        run_id = str(uuid.uuid4())
        first, second = ChatRuns(a), ChatRuns(b)
        request = {"mode": "investigate", "question": "验证租约", "repoSha": data["sha"],
                   "indexVersion": data["indexVersion"], "model": "gpt-4.1-mini", "effort": "default"}
        first.start(run_id, repo, session, request)
        first_claim = first.claim(run_id)
        assert first_claim is not None
        old, _ = first_claim
        assert second.claim(run_id) is None
        a.db.execute("UPDATE chat_runs SET lease_until=0 WHERE id=?", (run_id,))
        second_claim = second.claim(run_id)
        assert second_claim is not None
        new, _ = second_claim
        assert new > old
        with pytest.raises(RunUnavailable):
            first.checkpoint(run_id, old, 0, "expired", {}, [])
        second.checkpoint(run_id, new, 0, "valid", True, [{"type": "step", "label": "已接管"}])
        assert second.steps(run_id) == [("valid", True)]
        assert first.control(run_id, "pause")["state"] == "pausing"
        with pytest.raises(RunUnavailable):
            second.boundary(run_id, new)
        assert second.row(run_id)["state"] == "paused"
        with pytest.raises(RunConflict, match="源码版本"):
            first.control(run_id, "resume", version="new-version")
        assert first.control(run_id, "stop")["state"] == "cancelled"
    finally:
        a.close()
        b.close()
