"""Exercise the web entry point with a deterministic provider and real durable run storage."""
import json
from contextlib import closing

import httpx

from conftest import DEMO, investigation_calls, provider_reply, run_chat, running_client
from repopilot.legacy_agent import ask_agent
from repopilot.chat_runs import ChatRuns
from repopilot.server import create_app
from repopilot.store import Store
from repopilot.trajectory import PAGE_SIZE, PART_LIMIT, part


async def test_live_and_saved_inputs_match_the_provider_after_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    calls = investigation_calls("a.py", "marker = 1", "找到定义")
    bad = ("review_facts", {"findings":[{"fact":1, "finding":"找到定义",
                                        "evidence":[{"source":"S1","startLine":33,"endLine":33}]}]})
    scripted = iter([*calls[:2], bad, calls[2]])
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        if "tools" not in requests[-1]:
            return httpx.Response(200, json={"choices": [{"message": {"content": "入口由 marker 定义。[S1]"}}],
                                             "usage": {"prompt_tokens": 45, "completion_tokens": 8}})
        response = provider_reply(next(scripted)).json()
        response["choices"][0]["message"]["reasoning_content"] = "private-fixture-sentinel"
        return httpx.Response(200,json=response)

    async def agent(**kwargs):
        return await ask_agent(**kwargs, transport=httpx.MockTransport(provider))

    with closing(Store(tmp_path/"project.db")) as store:
        repo = store.save_repository(DEMO["meta"], [{"path":"a.py","content":"marker = 1"}])["id"]
        session = store.default_session(repo)["id"]
        app = create_app(store=store, agent=agent)
        async with running_client(transport=httpx.ASGITransport(app=app),base_url="http://127.0.0.1:3211") as client:
            response = await run_chat(client, {"repo":repo, "sessionId":session, "model":"gpt-4.1-mini",
                                               "question":"定义在哪？"},stream=True)
            events = [json.loads(l[6:]) for l in response.text.splitlines() if l.startswith("data: ")]
            result = events[-1]["result"]
            url = "/api/chat/run/execution"
            params = {"repo":repo,"session":session,"run":result["runId"]}
            assert (await client.get(url,params={**params,"session":"other"})).status_code == 404
            steps = result["executionSteps"]
            assert len({s["stepId"] for s in steps}) == len(steps)
            read_id = "tool:2:read_file"
            live = [e["step"] for e in events if e["type"]=="trajectory"]
            assert [e["status"] for e in live if e["stepId"]==read_id] == ["running","done"]
            assert all("parts" not in e for e in live)
            runs = ChatRuns(store)
            runs.prune(-1)
            assert (await client.get(url,params=params)).json()["steps"] == steps
            review_id = "tool:3:review_facts"
            assert next(s for s in steps if s["stepId"]==review_id)["status"] == "failed"
            assert review_id in next(s for s in steps if s["stepId"]=="model:4")["consumed"]

            async def blocks(step_id):
                query = {**params,"step":step_id}
                manifest = (await client.get(url,params=query)).json()["parts"]
                texts = [(await client.get(url,params={**query,"part":i})).json()["text"]
                         for i in range(len(manifest))]
                return list(zip(manifest,texts))
            submitted = await blocks("model:4")
            feedback = next(json.loads(t)["content"] for p,t in submitted if p["tab"]=="input" and p["link"]==review_id)
            assert feedback == requests[-2]["messages"][-1]["content"]
            writing = await blocks("write-answer")
            assert [json.loads(t) for p,t in writing if p["tab"] == "input"] == requests[-1]["messages"]
            assert result["answer"] == "入口由 marker 定义。[S1]"
            assert result["usage"]["output"] == 8
            audit = next(json.loads(t) for p,t in await blocks(review_id) if p["tab"]=="checks")
            assert len(audit["本次已通过的检查"]) == 1 and "已读取" in audit["本次已通过的检查"][0]
            assert any(p["link"]==read_id for p,t in await blocks("answer"))
            assert any(p["tab"]=="schema" and "read_file" in t for p,t in await blocks(read_id))
            assert any(p["tab"]=="sent" and "1: marker = 1" in t for p,t in await blocks(read_id))
            assert not store.db.execute("SELECT 1 FROM trajectory_blobs WHERE body LIKE ?",
                                        ("%private-fixture-sentinel%",)).fetchone()


def test_pages_deduplicate_redact_and_survive_cancellation():
    with closing(Store(":memory:")) as store:
        repo = store.save_repository(DEMO["meta"],DEMO["files"])["id"]
        session = store.default_session(repo)["id"]
        runs = ChatRuns(store)
        runs.start("r",repo,session,dict(question="问",mode="agent",repoSha="sha",indexVersion="v",model="m",effort="default"))
        claim = runs.claim("r")
        assert claim
        epoch,_ = claim
        text = "本"* (PART_LIMIT+1)
        entry = dict(kind="model",stepId="model:1",round=1,label="模型请求",status="running")
        runs.observe("r",epoch,entry,[part("input","重复",text),part("input","相同",text),
                                      part("input","配置",{"authorization":"private", "content":'{"password":"private"}'})])
        assert store.db.execute("SELECT count(*) FROM trajectory_blobs").fetchone()[0] == 2
        assert "private" not in runs.trajectory.detail("r","model:1",2)["text"]
        first = runs.trajectory.detail("r","model:1",0)
        assert first["next"] == PAGE_SIZE and first["truncated"]
        end = runs.trajectory.detail("r","model:1",0,PART_LIMIT-1)
        assert end["text"] == "本" and end["next"] is None
        runs.control("r","stop")
        assert runs.trajectory.steps("r")[0]["status"] == "cancelled"
        assert runs.unfinished_history(repo,session)[0]["runId"] == "r"
