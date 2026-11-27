from contextlib import closing
import json

import httpx
import pytest

from repopilot.conversation import compact_turn
from conftest import DEMO
from repopilot.server import create_app
from repopilot.store import Store


def model_config(model="gpt-6.2-astra"):
    return {"model": model, "base": "https://model.test", "key": "fixture"}


def response(raw):
    return httpx.Response(200, json={"status": "completed", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": json.dumps(raw, ensure_ascii=False)}]}]})


async def test_generated_checkpoint_reaches_followup_and_regeneration(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("LLM_BASE_URL", "https://model.test")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    packets, handoffs = [], []
    qs = ["缓存的键如何生成？", "它到期后呢？", "安装命令是什么？"]
    progress = ["实现委托给 `entryKey`；失效逻辑尚待核实。", "先前生成的状态", "已确认到期返回空。", "新的安装主题"]

    def provider(req):
        body = json.loads(req.content)
        assert req.url.path == "/responses" and body["model"] == "gpt-6.2-astra"
        assert body["store"] is False and "tools" not in body
        packets.append(json.loads(body["input"][1]["content"]))
        return response({"topic": "缓存键与失效" if len(packets) < 4 else "安装", "focus": "本轮的对象",
                         "progress": progress[len(packets)-1], "sourceId": "S1"})

    async def agent(**kw):
        handoffs.append(kw.get("continuation"))
        return {"answer": "模型原回答 [S1]", "sources": [{"id": "S1", "path": "lib.py", "text": "repository payload"},
                                                       {"id": "S2", "path": "uncited.py"}], "trace": []}

    with closing(Store(tmp_path/"repo.db")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])
        app = create_app(store=store, agent=agent, compaction_transport=httpx.MockTransport(provider))
        args = {"repo": repo["id"], "model": "gpt-6.2-astra"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:3211") as client:
            first = (await client.post("/api/chat", json=dict(args, question=qs[0]))).raise_for_status().json()
            assert first["continuationStateMethod"] == "model" and first["continuationState"]["progress"] == progress[0]
            stream = (await client.post("/api/chat/stream", json=dict(args, question=qs[1]))).raise_for_status()
            events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
            latest = events[-1]["result"]
            assert events[-1]["type"] == "done" and latest["answer"] == "模型原回答 [S1]"
            assert handoffs[-1] == first["continuationState"] == packets[1]["previous"]
            regenerated = (await client.post("/api/chat", json=dict(args, regenerateId=latest["id"]))).raise_for_status().json()
            assert packets[2]["previous"] == handoffs[-1] == first["continuationState"]
            assert regenerated["id"] == latest["id"] and regenerated["continuationState"]["progress"] == progress[2]
            await client.post("/api/chat", json=dict(args, question=qs[2]))
        assert [p["citedFiles"] for p in packets] == [{"S1": "lib.py"}]*4
        assert all("repository payload" not in str(p) for p in packets)
        assert packets[-1]["previous"] is None and handoffs[-1] is None
        assert store.history(repo["id"], first["sessionId"])[1]["continuationState"] == regenerated["continuationState"]


@pytest.mark.parametrize("failure", ["timeout", "bad-json", "invented-source", "oversize", "http", "incomplete"])
async def test_compaction_fails_back_to_bounded_local_state(failure):
    def provider(req):
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout", request=req)
        if failure == "http":
            return httpx.Response(503)
        if failure == "bad-json":
            return httpx.Response(200, content="not JSON")
        if failure == "incomplete":
            return httpx.Response(200, json={"status": "incomplete"})
        return response({"topic": "话题", "progress": "内容"*100 if failure == "oversize" else "已核实",
                         "sourceId": "S2" if failure == "invented-source" else ""})

    state, method = await compact_turn("新话题", "检查实现。[S1]", [{"id":"S1","path":"a.go"}], None,
                                       model_config(), httpx.MockTransport(provider))
    assert method == "extractive" and state == {"topic":"新话题","progress":"检查实现。","file":"a.go"}


async def test_deepseek_chat_completions_compaction():
    def provider(req):
        assert req.url.path == "/chat/completions"
        assert json.loads(req.content)["max_tokens"] == 1200
        return httpx.Response(200, json={"choices":[{"message":{"content":'{"topic":"验证","progress":"待查"}'}}]})

    args = ("验证", "待查", [], None, model_config("deepseek-flash"))
    state, method = await compact_turn(*args, httpx.MockTransport(provider))
    assert method == "model" and state["progress"] == "待查"
