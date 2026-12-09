from conftest import investigation_transport, running_client, run_chat
import json

import httpx

from repopilot.legacy_agent import ask_agent
from conftest import DEMO
from repopilot.server import create_app
from repopilot.store import Store


async def test_repeated_regeneration_uses_original_question_in_current_session():
    store = Store(":memory:")
    repo = store.save_repository(DEMO["meta"], DEMO["files"])
    rid = repo["id"]
    session = store.default_session(rid)["id"]
    original = "具体是哪 85 项技能、16 个斜杠命令？"
    for question in (original, "重新生成"):
        store.add_chat(rid, {"question":question, "answer":"旧回答"}, session)
    seen = []
    async def agent(**kwargs):
        seen.append(kwargs["question"])
        return {"answer":"核对完毕", "sources":[], "trace":[]}
    app = create_app(store=store, agent=agent)
    async with running_client(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:3211") as client:
        for _ in range(2):
            result = await run_chat(client, {"repo":rid, "sessionId":session, "question":"重新生成"})
            result.raise_for_status()
            assert result.json()["question"] == "重新生成" and result.json()["effectiveQuestion"] == original
        assert seen == [original, original]
        other = store.create_session(rid, "新会话")["id"]
        result = await run_chat(client, {"repo":rid, "sessionId":other, "question":"重新生成"})
        assert result.status_code == 400
    store.close()



async def test_v1_long_session_retrieves_old_topic_and_excludes_other_session_and_old_index(monkeypatch):
    monkeypatch.setenv("REPOPILOT_CONTEXT_POLICY", "v1")
    store = Store(":memory:")
    repo = store.save_repository(DEMO["meta"], DEMO["files"])
    repo_id = repo["id"]
    session = store.create_session(repo_id, "main")
    other = store.create_session(repo_id, "other")
    store.add_chat(repo_id, {"question": "oldindexword", "answer": "wrong version",
                             "indexVersion": "old"}, session["id"])
    store.add_chat(repo_id, {"question": "otherthreadword", "answer": "wrong session"}, other["id"])
    store.add_chat(repo_id, {"question": "ttlcache key", "answer": "Use workspace ID [S1]."}, session["id"])
    for number in range(25):
        store.add_chat(repo_id, {"question": f"topic {number}", "answer": f"answer {number}"}, session["id"])

    requests = []

    def provider(request):
        body = json.loads(request.content)
        requests.append(body["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "Follow-up [S1]"}}]})

    async def agent(**kwargs):
        config = {"base": "https://model.test", "key": "test", "model": "gpt-4.1-mini"}
        return await ask_agent(**{**kwargs, "config": config}, transport=investigation_transport(provider))

    async with running_client(transport=httpx.ASGITransport(app=create_app(store=store, agent=agent)),
                                 base_url="http://127.0.0.1:3211") as client:
        response = await run_chat(client, {"repo": repo_id, "sessionId": session["id"],
                                     "question": "ttlcache oldindexword otherthreadword"})
        assert response.status_code == 200
        answer = response.json()
        summary = answer["sessionSummary"]
        assert summary["olderTurns"] == 22
        assert len(summary["topics"]) == 6
        assert {"question": "ttlcache key", "answer": "Use workspace ID ."} in summary["topics"]
        assert any("Use workspace ID" in message["content"] for message in requests[0])
        assert not any("wrong session" in message["content"] or "wrong version" in message["content"]
                       for message in requests[0])
        assert sum(message["role"] == "assistant" for message in requests[0]) == 4

    store.close()



async def test_retired_notes_stay_out_of_chat_context_and_old_answers_remain_readable():
    store = Store(":memory:")
    repo = store.save_repository(DEMO["meta"], DEMO["files"])
    repo_id = repo["id"]
    session = store.default_session(repo_id)["id"]
    for tag in ("memoriesUsed", "contextMemoryRefs"):
        store.add_chat(repo_id, {"question": "legacy", "answer": "legacy answer", tag: [{"id": "note", "revision": 1}]}, session)
    store.add_chat(repo_id, {"question": "ordinary", "answer": "eligible", "memoriesUsed": []}, session)
    seen = []

    async def agent(**kwargs):
        seen.append(kwargs)
        return {"answer": "current", "sources": [], "trace": [], "mode": "agent"}

    async with running_client(transport=httpx.ASGITransport(app=create_app(store=store, agent=agent)),
                                 base_url="http://127.0.0.1:3211") as client:
        result = await run_chat(client, {"repo": repo_id, "sessionId": session, "question": "next"})
        assert result.status_code == 200
        assert "memoriesUsed" not in result.json() and "memories" not in seen[0]
        assert [turn["question"] for turn in seen[0]["history"]] == ["ordinary"]
        history = store.history(repo_id, session)
        assert history[0]["answer"] == history[1]["answer"] == "legacy answer"
        assert all("memoriesUsed" not in turn and "contextMemoryRefs" not in turn for turn in history)
        assert (await client.get("/api/learning")).status_code == 404
        assert (await client.post("/api/learning/create", json={})).status_code == 404
        assert (await client.get("/learning.js")).status_code == 404
        assert not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='learning_records'").fetchone()
    store.close()
