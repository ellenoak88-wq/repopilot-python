from conftest import investigation_transport, investigation_calls, provider_reply
from conftest import running_client, run_chat
import json
from contextlib import closing

import httpx

from repopilot.legacy_agent import ask_agent
from repopilot.conversation import continuation_state, next_state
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
    assert resumed["focus"] == state["focus"] and "refreshCache" in resumed["progress"]
    gap = next_state("为什么？", "说明" * 60 + "。尚未确认写入时机。", [])
    assert "尚未确认写入时机" in gap["progress"]


async def test_v1_real_chat_uses_checkpoint_for_search_and_prompt_then_resets(tmp_path, monkeypatch):
    monkeypatch.setenv("REPOPILOT_CONTEXT_POLICY", "v1")
    captured = []
    openings = ["CacheRegistry 缓存策略", "它什么时候过期？", "失败时呢？", "有测试吗？", "然后呢？", "继续"]
    answers = iter(["缓存按 workspaceKey 保存。[S1]"] * 5 + ["已确认过期行为。[S1]", "新主题。[S1]"])

    async def agent(**kwargs):
        cfg = {"key": "key", "base": "https://model.test", "model": "gpt-4.1-mini"}
        file = next(f for f in kwargs["files"] if f["path"] == ("install.md" if kwargs["question"] == "如何安装 Redis？" else "cache.py"))
        calls = iter(investigation_calls(file["path"], file["content"].splitlines()[0], next(answers)))
        def provider(request):
            messages = json.loads(request.content)["messages"]
            if not any(m["role"] == "tool" for m in messages):
                captured.append(messages)
            return provider_reply(next(calls))
        return await ask_agent(**{**kwargs, "config": cfg}, transport=investigation_transport(provider))

    with closing(Store(tmp_path/"repo.db")) as store:
        repo = store.save_repository(DEMO["meta"], [
            {"path": "cache.py", "content": "class CacheRegistry:\n    workspaceKey = 42"},
            {"path": "install.md", "content": "如何安装 Redis"},
        ])
        session = store.default_session(repo["id"])["id"]
        app = create_app(store=store, agent=agent)
        async with running_client(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:3211") as client:
            args = {"repo": repo["id"], "sessionId": session}
            result = None
            for q in openings:
                result = (await run_chat(client, {**args, "question": q})).raise_for_status().json()
                assert result["sources"][0]["path"] == "cache.py"
                assert result["continuationState"]["topic"] == openings[0]
                checkpoints = [m for m in captured[-1] if m["content"].startswith("以下会话记录")]
                assert len(checkpoints) == int(q != openings[0])
                if checkpoints:
                    assert checkpoints[0]["role"] == "user" and "cache.py" in checkpoints[0]["content"]
                assert any(m["content"] == q for m in captured[-1])
            assert result is not None
            assert result["sessionSummary"]["olderTurns"] == 1
            assert sum(m["role"] == "assistant" for m in captured[-1]) == 4
            new = (await run_chat(client, {**args, "question": "如何安装 Redis？"})).raise_for_status().json()
            assert new["continuationState"]["topic"] == "如何安装 Redis？" and new["sources"][0]["path"] == "install.md"
            assert not any(m["content"].startswith("以下会话记录") for m in captured[-1])
            assert len(captured) == 7



def test_checkpoint_is_scoped_by_session_and_snapshot():
    with closing(Store(":memory:")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])
        rid, version = repo["id"], repo["indexVersion"]
        session = store.default_session(rid)["id"]
        other = store.create_session(rid, "other")["id"]
        for sid, v, topic in [(session, version, "目标"), (other, version, "别的会话"), (session, "stale", "旧快照")]:
            store.add_chat(rid, {"question": topic, "answer": "done", "indexVersion": v,
                                 "continuationState": {"topic": topic}}, sid)
        turns = store.context_history(rid, session, version, 104)
        assert continuation_state(turns, "继续") == {"topic": "目标"}
