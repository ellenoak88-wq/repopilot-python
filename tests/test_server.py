from conftest import checklist_proof, checklist_intro
from conftest import running_client, run_chat
import asyncio
import base64
import hashlib
import json
import re
import uuid

import httpx
import pytest

from conftest import DEMO
from test_hybrid import FakeEmbedder
from repopilot.chat_history import ChatHistory
from repopilot.chat_runs import ChatRuns
from repopilot.context_budget import tokens
from repopilot.server import create_app
from repopilot.store import Store

BASE = "http://127.0.0.1:3211"
REPO = DEMO["meta"]["id"]


@pytest.fixture
def store():
    s = Store(":memory:")
    s.save_repository(DEMO["meta"], DEMO["files"])
    yield s
    s.close()


async def test_offline_diagram_frame_policy(store, offline_agent):
    """Both bundled renderer scripts must load inside the sandbox without relaxing the chat page policy."""
    app = create_app(store=store, agent=offline_agent, port=3211)
    async with running_client(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        page = await client.get("/")
        frame = await client.get("/mermaid-frame.html")
        assert frame.status_code == 200
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        policy, = frame.headers.get_list("content-security-policy")
        assert "sandbox allow-scripts;" in policy and "default-src 'none'" in policy
        scripts = re.findall(r"<script>(.*?)</script>", frame.text, flags=re.S)
        assert len(scripts) == 2
        for script in scripts:
            digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
            assert f"'sha256-{digest}'" in policy


async def test_session_context_tracks_dialogue_and_compaction(store, offline_agent, monkeypatch):
    """The meter and archive agree at the threshold, including the pending question exactly once."""
    monkeypatch.setenv("REPOPILOT_CONTEXT_INPUT_CAP", "5000")
    monkeypatch.setenv("REPOPILOT_CONTEXT_POLICY", "v2")
    session = store.default_session(REPO)["id"]
    other = store.create_session(REPO, "other")["id"]
    app = create_app(store=store, agent=offline_agent, port=3211)
    async with running_client(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        async def measure(sid):
            response = await client.get("/api/chat/usage", params={"repo": REPO, "session": sid})
            assert response.status_code == 200
            return response.json()["sessionContext"]

        assert await measure(session) == {"used": 0, "threshold": 4250, "estimated": True}
        text = "a " * 2124
        first = store.add_chat(REPO, {"question": "a", "answer": text}, session)["id"]
        before = tokens("a") + tokens(text)
        assert (await measure(session))["used"] == before == 4249
        limits = {"input": 5000, "trigger": 85}
        view = ChatHistory.current(store, REPO, session)
        recent = view.recent(100, 200)
        assert view.archive(recent, limits)[1] is None
        assert view.archive(recent, limits, "b")[1]["end"] == first
        runs = ChatRuns(store)
        repo = store.get(REPO)
        runs.start("live", REPO, session, {"question": "b", "budget": limits, "historyUntil": first,
                   "model": "model", "effort": "default", "repoSha": repo["sha"], "indexVersion": repo["indexVersion"]})
        monkeypatch.setenv("REPOPILOT_CONTEXT_INPUT_CAP", "10000")
        assert await measure(session) == {"used": 4250, "threshold": 4250, "estimated": True}
        assert await measure(other) == {"used": 0, "threshold": 8500, "estimated": True}
        claim = runs.claim("live")
        runs.complete("live", claim[0], {"question": "b", "answer": "ok", "historyCompaction":
                      {"start": 0, "end": first, "summary": "摘要"}}, [])
        assert await measure(session) == {"used": tokens("摘要") + tokens("b") + tokens("ok"),
                                          "threshold": 8500, "estimated": True}


async def test_api_reader_sessions_and_stream(store, offline_agent):
    async with running_client(transport=httpx.ASGITransport(app=create_app(store=store, agent=offline_agent, port=3211)), base_url=BASE) as c:
        assert (await c.get("/api/health")).json() == {"status": "ok"}
        assert (await c.get("/api/status")).json()["backend"] == "python"
        assert (await c.get("/app.js")).headers["content-type"].startswith("text/javascript")
        assert (await c.get("/.env")).status_code == 404
        assert (await c.get("/api/wiki/auto", params={"repo": REPO})).status_code == 404
        assert (await c.post("/api/wiki/model", json={"repo": REPO, "model": "gpt-5.4-mini"})).status_code == 404
        assert not store.has_table("wiki_editions")
        reader = await c.get("/api/file", params={"repo": REPO, "path": "README.md"})
        assert reader.json()["lines"] == 18
        assert (await c.get("/api/file", params={"repo": REPO, "path": "../../.env"})).status_code == 404
        session = (await c.post("/api/sessions/create", json={"repo": REPO, "title": "测试会话"})).json()
        payload = {"repo": REPO, "sessionId": session["id"], "question": "安装启动"}
        stream = await run_chat(c, stream=True, payload=payload)
        events = [json.loads(s[6:]) for s in stream.text.split("\n\n") if s.startswith("data: ")]
        assert events[-1]["type"] == "done"
        answer = events[-1]["result"]
        data = (await c.get("/api/repo", params={"id": REPO, "session": session["id"]})).json()
        assert data["history"] == [answer]
        assert (await c.post("/api/sessions/rename", json={"repo": REPO, "sessionId": session["id"], "title": "已改名"})).status_code == 200
        listed = (await c.get("/api/sessions", params={"repo": REPO})).json()
        assert next(s for s in listed if s["id"] == session["id"])["title"] == "已改名"
        assert (await c.post("/api/sessions/delete", json={"repo": REPO, "sessionId": session["id"]})).status_code == 200
        assert (await c.get("/api/repo", params={"id": REPO, "session": session["id"]})).status_code == 404



async def test_retired_routes_and_chat_modes(store):
    """Retired clients fail explicitly before queuing a model request."""
    app = create_app(store=store, port=3211)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        body = {"repo": REPO, "question": "安装", "runId": str(uuid.uuid4())}
        for route in ("/api/chat", "/api/chat/stream", "/api/retrieval/build"):
            assert (await client.post(route, json=body)).status_code == 404
        assert (await client.get("/api/retrieval/status", params={"repo": REPO})).status_code == 404
        for mode in ("bm25", "hybrid", "weighted"):
            assert (await client.post("/api/chat/runs", json={**body, "retrieval": mode})).status_code == 400


async def test_validation_and_security(store):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store=store, port=3211)), base_url=BASE) as c:
        assert (await c.get("/api/repos", headers={"Host": "evil.test"})).status_code == 403
        assert (await c.post("/api/import", json={}, headers={"Origin": "https://evil.test"})).status_code == 403
        assert (await c.post("/api/import", content="{}")).status_code == 415
        assert (await c.post("/api/import", json=[])).status_code == 400
        assert (await c.post("/api/import", content="{", headers={"content-type": "application/json"})).status_code == 400
        assert (await c.post("/api/import", json={"x": "a" * 20001})).status_code == 413
        for field in [{"question": ""}, {"sessionId": []}, {"model": []}, {"effort": {}}, {"mode": "extractive"}]:
            result = await c.post("/api/chat/runs", json={"runId":str(uuid.uuid4()), "repo": REPO, "question": "test", **field})
            assert result.status_code in (400, 404), result.text


async def test_import_job_and_busy_lock(store):
    gate = asyncio.Event()
    async def importer(value, progress):
        await gate.wait()
        progress("done", 90)
        return DEMO
    app = create_app(store=store, importer=importer, port=3211, embedder=FakeEmbedder())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        response = await c.post("/api/import", json={"url": "acme/repo"})
        assert response.status_code == 202
        assert (await c.post("/api/import", json={})).status_code == 409
        gate.set()
        for _ in range(20):
            job = (await c.get(f"/api/jobs/{response.json()['id']}")).json()
            if job["state"] == "done":
                break
            await asyncio.sleep(.01)
        else:
            raise AssertionError("Import job did not finish")
        assert job["repo"]["id"] == REPO
        assert job["firstImport"] and job["checklistChoice"] and not job["warnings"]
        assert (await c.get("/api/checklist", params={"repo": REPO})).json()["plan"] is None
        index = (await c.get("/api/document-index", params={"repo": REPO})).json()
        assert any(t["kind"] == "markdown" and t["enabled"] for t in index["types"])
        local = await c.post("/api/checklist/generate", json={"repo": REPO, "revision": 0, "generation": "local"})
        assert local.json()["plan"]["method"] == "evidence"


async def test_chat_in_other_repo_during_import(tmp_path, monkeypatch):
    from threading import Event

    store = Store(tmp_path / "projects.db")
    existing = store.save_repository(DEMO["meta"], DEMO["files"])
    target = "test/importing"
    # Sync an existing snapshot to exercise the same-repo write guard too.
    store.save_repository({**DEMO["meta"], "id":target, "demo":False}, DEMO["files"])
    writing, finish_write = Event(), Event()
    answering, finish_answer = asyncio.Event(), asyncio.Event()
    original_save = Store.save_repository
    def delayed_save(self, meta, files):
        writing.set()
        if not finish_write.wait(5):
            raise RuntimeError("write was never released")
        return original_save(self, meta, files)
    monkeypatch.setattr(Store, "save_repository", delayed_save)

    async def importer(value, progress):
        return {"meta": {**DEMO["meta"], "id":target, "demo":False, "sha":"new"}, "files":DEMO["files"]}
    async def agent(**kwargs):
        assert kwargs["repo"]["id"] == existing["id"]
        answering.set()
        await finish_answer.wait()
        return {"answer":"另一个项目的回答", "sources":[], "trace":[]}

    app = create_app(store=store, importer=importer, agent=agent, embedder=FakeEmbedder())
    try:
        async with running_client(
                transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
            job = (await c.post("/api/repo/sync", json={"repo":target})).raise_for_status().json()
            assert await asyncio.to_thread(writing.wait, 2)
            assert (await c.post("/api/chat/runs", json={"runId":str(uuid.uuid4()),"repo":target,"question":"同步中"})).status_code == 409
            assert (await c.post("/api/repos/delete", json={"repo":target})).status_code == 409
            session = (await c.post("/api/sessions/create",json={"repo":REPO,"title":"后台导入期间"})).raise_for_status().json()
            page = (await c.get("/api/repo", params={"id":REPO,"session":session["id"]})).raise_for_status().json()
            assert page["session"]["id"] == session["id"]
            body = {"repo":REPO, "sessionId":session["id"], "question":"代码入口？"}
            reply = asyncio.create_task(run_chat(c, body))
            await asyncio.wait_for(answering.wait(), 2)
            finish_write.set()
            status = job
            for _ in range(100):
                status = (await c.get("/api/jobs/"+job["id"])).json()
                if status["state"] != "running":
                    break
                await asyncio.sleep(.01)
            assert status["state"] == "done" and status["repo"]["sha"] == "new"
            assert status["firstImport"] is False
            # Completing the import must not release the chat's foreground guard.
            assert (await c.post("/api/chat/runs",json={**body,"runId":str(uuid.uuid4())})).status_code == 409
            finish_answer.set()
            assert (await asyncio.wait_for(reply,2)).status_code == 200
            assert store.history(REPO,session["id"])[-1]["answer"] == "另一个项目的回答"
            assert not store.history(target)
    finally:
        finish_write.set()
        finish_answer.set()
        store.close()



@pytest.mark.parametrize("valid", [True, False])
async def test_import_uses_configured_model_and_indexes_even_on_generation_error(store, monkeypatch, valid):

    async def importer(value, progress):
        return DEMO

    async def generate(messages, config, **kwargs):
        assert "简体中文" in messages[0]["content"] and config["key"] == "fixture"
        assert config["model"] == "gpt-5.4-mini"
        packet = json.loads(messages[1]["content"])
        tasks = packet["tasks"]
        return {"introductionEvidence":checklist_intro(packet), "introduction": "先阅读项目说明，再查看测试。" if valid else "Intro",
                "descriptions": {t["id"]: {"summary": "核对入口。", "detail": "阅读文件并核对实现。",
                                 "evidence":[checklist_proof(t["sources"][0])]} for t in tasks}}

    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setattr("repopilot.checklist.request_json", generate)
    app = create_app(store=store, importer=importer, embedder=FakeEmbedder(), port=3211)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        started = (await c.post("/api/import", json={"url": REPO, "model":"gpt-5.4-mini"})).json()
        await asyncio.sleep(0)
        job = (await c.get("/api/jobs/" + started["id"])).json()
        assert job["state"] == "done" and not job["checklistChoice"]
        index = (await c.get("/api/document-index", params={"repo": REPO})).json()
        assert any(t["kind"] == "markdown" and t["enabled"] for t in index["types"])
        checklist = {}
        for _ in range(50):
            checklist = (await c.get("/api/checklist", params={"repo": REPO})).json()
            if not checklist["generating"]:
                break
            await asyncio.sleep(.01)
        plan = checklist["plan"]
        if valid:
            assert not job["warnings"] and plan["method"] == "model"
            assert plan["introduction"].startswith("先阅读") and all(t["source"]["text"] for t in plan["tasks"])
        else:
            assert "中文清单格式" in (await c.get("/api/checklist", params={"repo": REPO})).json()["generationError"] and plan is None
            retry = await c.post("/api/checklist/generate", json={"repo": REPO, "revision": 0, "generation": "local"})
            retry.raise_for_status()
            refreshed = (await c.get("/api/checklist", params={"repo": REPO})).json()
            assert refreshed["plan"] and refreshed["generationError"] is None


async def test_stream_error_is_not_saved_and_releases_lock(store):
    async def agent(**kwargs):
        kwargs["on_event"]({"type": "delta", "delta": "partial"})
        raise ValueError("upstream failed")
    app = create_app(store=store, agent=agent, port=3211)
    async with running_client(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        response = await run_chat(c, stream=True, payload={"repo": REPO, "question": "test"})
        events = [json.loads(s[6:]) for s in response.text.split("\n\n") if s.startswith("data: ")]
        assert events[-1]["type"] == "error" and "upstream failed" in events[-1]["error"]
        assert store.history(REPO) == []
        assert (await c.post("/api/repos/pin", json={"repo": REPO, "pinned": True})).status_code == 200


async def test_background_chat_replays_after_disconnect_and_resumes_same_run(store):
    entered, finish_search, resumed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def agent(*, on_event, progress, **kwargs):
        async def search():
            calls.append("search")
            on_event({"type": "step", "label": "查代码", "detail": "已找到入口"})
            entered.set()
            await finish_search.wait()
            return "入口"

        async def read():
            calls.append("read")
            resumed.set()
            return "已核对原文"

        await progress.step("search", search)
        answer, _ = await progress.step("read", read)
        return {"answer": answer, "sources": [], "trace": []}

    app = create_app(store=store, agent=agent, port=3211)
    sid = store.default_session(REPO)["id"]
    payload = {"repo": REPO, "sessionId": sid, "runId": str(uuid.uuid4()), "question": "如何启动？"}
    params = {"repo": REPO, "session": sid, "run": payload["runId"]}

    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        started = await client.post("/api/chat/runs", json=payload)
        assert started.status_code == 202
        await asyncio.wait_for(entered.wait(), 2)

        # Break one live SSE subscription without giving it ownership of the Agent task.
        request = asyncio.Queue()
        request.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        received = []

        async def send(message):
            if message.get("body", b"").startswith(b"data: "):
                received.append(json.loads(message["body"][6:]))
                request.put_nowait({"type": "http.disconnect"})

        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "method": "GET",
                 "scheme": "http", "path": "/api/chat/run/events", "query_string": str(httpx.QueryParams(params)).encode(),
                 "headers": [(b"host", b"127.0.0.1:3211")], "server": ("127.0.0.1", 3211), "root_path": ""}
        await asyncio.wait_for(app(scope, request.get, send), 2)
        assert [event["seq"] for event in received] == [1]
        assert (await client.get("/api/chat/run", params=params)).json()["run"]["state"] == "running"

        command = "/api/chat/run/action"
        assert (await client.post(command, json={**payload, "action": "pause"})).json()["state"] == "pausing"
        finish_search.set()
        async with asyncio.timeout(2):
            while (await client.get("/api/chat/run", params=params)).json()["run"]["state"] != "paused":
                await asyncio.sleep(.01)
        assert calls == ["search"]
        assert not store.history(REPO, sid)
        opened = await client.get("/api/repo", params={"id": REPO, "session": sid})
        assert opened.json()["chatRun"]["id"] == payload["runId"]

        assert (await client.post(command, json={**payload, "action": "resume"})).status_code == 200
        await asyncio.wait_for(resumed.wait(), 2)
        replay = await asyncio.wait_for(client.get("/api/chat/run/events", params={**params, "after": 1}), 2)
        events = [json.loads(frame[6:]) for frame in replay.text.split("\n\n") if frame.startswith("data: ")]
        assert [event["seq"] for event in events] == list(range(2, len(events) + 2))
        assert events[-1]["type"] == "done"
        assert events[-1]["result"]["runId"] == payload["runId"]
        assert calls == ["search", "read"]
        assert (await client.post("/api/chat/runs", json=payload)).json()["state"] == "done"
        assert len(store.history(REPO, sid)) == 1
        assert (await client.get("/api/chat/run/events", params={**params, "session": "other"})).status_code == 404


async def test_second_web_instance_resumes_after_first_web_shuts_down(tmp_path, monkeypatch):
    from repopilot.chat_runs import ChatRuns, RunUnavailable

    filename = tmp_path / "shared.db"
    first, second = Store(filename), Store(filename)
    first.save_repository(DEMO["meta"], DEMO["files"])
    session = first.default_session(REPO)["id"]
    payload = {"repo": REPO, "sessionId": session, "runId": str(uuid.uuid4()), "question": "跨实例"}
    params = {"repo": REPO, "session": session, "run": payload["runId"]}
    searched, finish = asyncio.Event(), asyncio.Event()
    calls = []

    def worker(label):
        async def agent(*, on_event, progress, **kwargs):
            async def search():
                calls.append(("search", label))
                on_event({"type": "step", "label": "搜索", "detail": "已找到入口"})
                searched.set()
                await finish.wait()
                return "保存的入口"

            async def read():
                calls.append(("read", label))
                return "跨实例完成"

            await progress.step("search", search)
            answer, _ = await progress.step("read", read)
            return {"answer": answer, "sources": [], "trace": []}
        return agent

    app_a = create_app(store=first, agent=worker("A"), port=3211)
    app_b = create_app(store=second, agent=worker("B"), port=3211)
    runs = ChatRuns(second)
    action = "/api/chat/run/action"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url=BASE) as a, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_b), base_url=BASE) as b:
            async with app_a.router.lifespan_context(app_a):
                assert (await a.post("/api/chat/runs", json=payload)).status_code == 202
                await asyncio.wait_for(searched.wait(), 3)
                assert (await b.post(action, json={**payload, "action": "pause"})).json()["state"] == "pausing"
                finish.set()
                async with asyncio.timeout(3):
                    while (await b.get("/api/chat/run", params=params)).json()["run"]["state"] != "paused":
                        await asyncio.sleep(.01)
            assert calls == [("search", "A")]
            async with app_b.router.lifespan_context(app_b):
                assert (await b.post(action, json={**payload, "action": "resume"})).json()["state"] == "queued"
                replay = await asyncio.wait_for(b.get("/api/chat/run/events", params=params), 4)
                assert "跨实例完成" in replay.text
                assert (await b.post("/api/chat/runs", json=payload)).json()["state"] == "done"
            assert calls == [("search", "A"), ("read", "B")]
            assert len(second.history(REPO, session)) == 1
            assert runs.claim(payload["runId"]) is None
    finally:
        first.close()
        second.close()
