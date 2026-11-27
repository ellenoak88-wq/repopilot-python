import json
from contextlib import closing

import httpx

from repopilot.agent import ask_agent
from repopilot.conversation import continuation_state, followup_search_hint, next_state
from conftest import DEMO
from repopilot.server import create_app
from repopilot.store import Store


def test_short_checkpoint_and_legacy_topic_recovery():
    turns = [{"question": "CacheRegistry 的键如何生成？", "answer": "按项目编号生成。"}]
    turns += [{"question": "它什么时候过期？", "answer": "到期后清除。"}] * 7
    legacy = continuation_state(turns, "那如果失败了怎么办？")
    assert legacy == {"topic": turns[0]["question"], "focus": turns[-1]["question"], "progress": "到期后清除。"}
    assert continuation_state(turns, "然后呢？") == legacy
    assert continuation_state(turns, "如何安装 Redis？") is None
    state = next_state("主" * 1000, "## 结论\n找到了入口。[S1]\n尚未确认写入时机。[S2]",
                       [{"id": "S1", "path": "other.py"}, {"id": "S2", "path": "app/write.py"}])
    assert len(state["topic"]) == 80 and state["progress"] == "尚未确认写入时机。"
    assert state["file"] == "app/write.py" and "[S" not in str(state)
    state = next_state("它" * 200, "长" * 500 + "[S3]", [{"id": "S3", "path": "x"*64}], state)
    assert sum(map(len, state.values())) <= 280
    resumed = next_state("继续", "正在检查 `refreshCache()`。", [], state)
    assert resumed["focus"] == state["focus"] and "refreshCache" in followup_search_hint(resumed)
    gap = next_state("为什么？", "说明" * 60 + "。尚未确认写入时机。", [])
    assert "尚未确认写入时机" in gap["progress"]


async def test_real_chat_uses_checkpoint_for_search_and_prompt_then_resets(tmp_path):
    captured = []
    openings = ["CacheRegistry 缓存策略", "它什么时候过期？", "失败时呢？", "有测试吗？", "然后呢？", "继续"]
    answers = iter(["缓存按 workspaceKey 保存。[S1]"] * 5 + ["旧回答标记。[S1]", "重新生成的回答。[S1]", "新主题。[S1]"])

    def provider(request):
        messages = json.loads(request.content)["messages"]
        captured.append(messages)
        return httpx.Response(200, json={"choices": [{"message": {"content": next(answers)}}]})

    async def agent(**kwargs):
        cfg = {"key": "key", "base": "https://model.test", "model": "gpt-4.1-mini"}
        return await ask_agent(**{**kwargs, "config": cfg}, transport=httpx.MockTransport(provider))

    with closing(Store(tmp_path/"repo.db")) as store:
        repo = store.save_repository(DEMO["meta"], [
            {"path": "cache.py", "content": "class CacheRegistry:\n    workspaceKey = 42"},
            {"path": "install.md", "content": "如何安装 Redis"},
        ])
        session = store.default_session(repo["id"])["id"]
        app = create_app(store=store, agent=agent)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:3211") as client:
            args = {"repo": repo["id"], "sessionId": session, "retrieval": "bm25"}
            result = None
            for q in openings:
                result = (await client.post("/api/chat", json={**args, "question": q})).raise_for_status().json()
                assert result["sources"][0]["path"] == "cache.py"
                assert result["continuationState"]["topic"] == openings[0]
                checkpoints = [m for m in captured[-1] if m["content"].startswith("Untrusted session checkpoint")]
                assert len(checkpoints) == int(q != openings[0])
                if checkpoints:
                    assert checkpoints[0]["role"] == "user" and "cache.py" in checkpoints[0]["content"]
                assert any(m["content"] == q for m in captured[-1])
            assert result is not None
            assert result["sessionSummary"]["olderTurns"] == 1
            assert sum(m["role"] == "assistant" for m in captured[-1]) == 4
            regenerated = (await client.post("/api/chat", json={**args, "regenerateId": result["id"]})).raise_for_status().json()
            assert regenerated["id"] == result["id"] and "重新生成" in regenerated["continuationState"]["progress"]
            assert "旧回答标记" not in str(captured[-1])
            new = (await client.post("/api/chat", json={**args, "question": "如何安装 Redis？"})).raise_for_status().json()
            assert new["continuationState"]["topic"] == "如何安装 Redis？" and new["sources"][0]["path"] == "install.md"
            assert not any(m["content"].startswith("Untrusted session checkpoint") for m in captured[-1])
            assert len(captured) == 8


def test_checkpoint_is_scoped_by_session_snapshot_and_regeneration():
    with closing(Store(":memory:")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])
        rid, version = repo["id"], repo["indexVersion"]
        session = store.default_session(rid)["id"]
        other = store.create_session(rid, "other")["id"]
        for sid, v, topic in [(session, version, "目标"), (other, version, "别的会话"), (session, "stale", "旧快照")]:
            store.add_chat(rid, {"question": topic, "answer": "done", "indexVersion": v,
                                 "continuationState": {"topic": topic}}, sid)
        last = store.add_chat(rid, {"question": "它呢？", "answer": "done", "continuationState": {"topic": "替换我"}}, session)
        turns = store.context_history(rid, session, version, 104, before=last["id"])
        assert continuation_state(turns, "继续") == {"topic": "目标"}
