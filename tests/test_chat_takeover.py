import asyncio
import json
import uuid

import httpx
import pytest

from conftest import DEMO
from repopilot.agent import ask_agent
from repopilot.chat_runs import ChatRuns, RunUnavailable
from repopilot.server import create_app
from repopilot.store import Store
from test_postgres import pg  # Conditional PostgreSQL integration fixture.


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_takeover_reuses_model_and_tools(backend, request, tmp_path, monkeypatch):
    """Resume the graph on another worker after it loses a model request in flight."""
    filename = tmp_path / "takeover.db"
    if backend == "postgres":
        request.getfixturevalue("pg")
        filename = None
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    first, second = Store(filename), Store(filename)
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

    compact = httpx.MockTransport(lambda _: httpx.Response(503))
    a = create_app(store=first, agent=agent_for("old"), compaction_transport=compact, port=3211)
    b = create_app(store=second, agent=agent_for("new"), compaction_transport=compact, port=3211)
    runs = ChatRuns(second, initialize=False)
    base = "http://127.0.0.1:3211"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url=base) as client:
            async with a.router.lifespan_context(a):
                assert (await client.post("/api/chat/runs", json=payload)).status_code == 202
                await asyncio.wait_for(reviewing.wait(), 6)
        old = runs.row(uid)
        assert runs.steps(uid) == []
        assert second.db.execute("SELECT count(*) FROM chat_graph_writes WHERE run_id=? AND channel='__return__'",
                                 (uid,)).fetchone()[0] == 7
        # Accelerate lease expiry without waiting for the real timeout.
        second.db.execute("UPDATE chat_runs SET lease_until=0,dispatch_after=0 WHERE id=?", (uid,))
        async with b.router.lifespan_context(b), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=b), base_url=base) as client:
            response = await asyncio.wait_for(client.get("/api/chat/run/events", params=query), 6)
            frames = [json.loads(frame[6:]) for frame in response.text.split("\n\n") if frame.startswith("data: ")]
            assert [event["seq"] for event in frames] == list(range(1, len(frames) + 1))
            assert sum(event["type"] == "source" for event in frames) == 1
            assert frames[-1]["type"] == "done"
            diag = await client.get("/api/operations", params={"id":uid})
            events = diag.json()["events"]
            assert [e["stage"] for e in events if e["event"] == "chat.claimed"] == ["start","takeover"]
            initial, reclaimed = [e for e in events if e["event"] == "chat.claimed"]
            assert "queue_ms" in initial and "takeover_ms" not in initial
            assert "queue_ms" not in reclaimed and reclaimed["takeover_ms"] >= 0
            assert [e["outcome"] for e in events if e["event"] == "chat.finished"] == ["success"]
            assert frames[-1]["result"]["operationId"] == uid
            assert len({e["request_id"] for e in events if e["event"] in ("chat.queued","chat.claimed","chat.finished")}) == 1
            assert "已核对启动源码" in frames[-1]["result"]["answer"]
            with pytest.raises(RunUnavailable):
                runs.checkpoint(uid, old["epoch"], 4, "late", {}, [])
            assert counts == {"plan": 1, "read": 1, "review": 2}
            assert len(second.history(repo, sid)) == 1
    finally:
        first.close()
        second.close()



async def test_completed_graph_resumes_before_chat_commit(tmp_path):
    """A worker lost after the last graph checkpoint must not regenerate the final answer."""
    from repopilot.chat_execution import Progress
    from repopilot.graph_execution import run_graph

    store = Store(tmp_path / "finished.db")
    try:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])
        sid = store.default_session(repo["id"])["id"]
        uid = str(uuid.uuid4())
        runs = ChatRuns(store)
        runs.start(uid, repo["id"], sid, {"mode": "investigate", "question": "启动", "repoSha": repo["sha"],
                   "indexVersion": repo["indexVersion"], "model": "fixture", "effort": "default"})
        claim = runs.claim(uid)
        assert claim is not None
        progress = Progress(runs, uid, claim[0], None, graph=True)
        calls = []

        async def answer():
            calls.append(True)
            return {"answer": "readme"}

        result = await run_graph(progress, answer)
        assert result["answer"] == {"answer": "readme"}
        assert await run_graph(Progress(runs, uid, claim[0], None, graph=True), answer) == result
        assert calls == [True]
    finally:
        store.close()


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
