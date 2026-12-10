from conftest import running_client, run_chat
import asyncio
import json

import httpx

from repopilot.agent import ask_agent
from repopilot.document_index import DocumentIndexes
from repopilot.hybrid import HybridRetrieval
from repopilot.server import create_app
from repopilot.store import Store
from test_hybrid import FakeEmbedder

META = {"id": "qa/docs", "sha": "one", "name": "docs", "url":"https://github.com/qa/docs"}
FILES = [{"path": "README.md", "content": "Launch the green service."},
         {"path": "options.json", "content": '{"port": 4100}'},
         {"path": "main.py", "content": "print(42)"}]


class PausedEmbedder(FakeEmbedder):
    def __init__(self):
        super().__init__()
        self.written = asyncio.Event()
        self.release = asyncio.Event()

    async def document_batches(self, texts):
        yield await self.documents(texts)
        self.written.set()
        await self.release.wait()


async def test_import_chat_cancel_revoke_and_semantic_citation():
    store = Store(":memory:")
    embedder = PausedEmbedder()
    async def importer(value, progress):
        return {"meta": META, "files": FILES}

    selected = []
    def provider(request):
        body = json.loads(request.content)
        if "tools" not in body:
            content = {"content": "启动绿色服务。[S1]"}
        else:
            assert steps, body["messages"][-1]
            name, args = steps.pop(0)
            if name == "read_file":
                assert "README.md" in body["messages"][-1]["content"]
            assert name in [t["function"]["name"] for t in body["tools"]]
            content = {"tool_calls": [{"id": name, "type": "function", "function":
                       {"name": name, "arguments": json.dumps(args)}}]}
        return httpx.Response(200, json={"choices": [{"message": content}]})

    steps = [("plan_search", {"facts": [{"fact": "如何启动", "terms": ["启动"]}]}),
             ("search_docs_semantic", {"fact": 1, "query": "Launch"}),
             ("read_file", {"fact": 1, "path": "README.md", "start": 1}),
             ("review_facts", {"findings": [{"fact": 1, "finding": "启动绿色服务。",
               "evidence": [{"source": "S1", "startLine": 1, "endLine": 1}]}]})]

    async def agent(**kwargs):
        selected.append("document_search" in kwargs)
        if not selected[-1]:
            return dict(answer="普通回答", sources=[], trace=[], mode="agent")
        kwargs["config"] = {"key":"fixture", "model":"gpt-4.1-mini", "base":"https://fixture"}
        return await ask_agent(**kwargs, transport=httpx.MockTransport(provider))

    app = create_app(store=store, importer=importer, agent=agent, embedder=embedder)
    params = {"repo": META["id"]}
    async with running_client(transport=httpx.ASGITransport(app=app), base_url="http://localhost:3211") as c:
        job = (await c.post("/api/import", json={"url": META["id"]})).json()
        await asyncio.wait_for(embedder.written.wait(), 2)
        assert (await c.get("/api/jobs/"+job["id"])).json()["state"] == "done"
        view = (await c.get("/api/document-index", params=params)).json()
        def kinds(data):
            return {t["kind"]: t for t in data["types"]}
        assert set(kinds(view)) == {"markdown","json"}
        assert kinds(view)["markdown"]["written"] == 1 and not kinds(view)["json"]["enabled"]
        async def action(op, kind):
            r = await c.post("/api/document-index", json={**params, "version":view["version"],"kind":kind,"action":op})
            assert r.status_code == 200, r.text
            return kinds(r.json())
        async def chat():
            r = await run_chat(c, {**params,"question":"如何启动？"})
            assert r.status_code == 200, r.text
            return r.json()
        await chat()
        assert selected == [False]
        assert (await action("cancel","markdown"))["markdown"]["state"] == "cancelled"
        await asyncio.sleep(0)
        assert not store.db.execute("SELECT 1 FROM doc_markdown_batches").fetchone()
        await action("retry","markdown")
        embedder.release.set()
        async def wait_ready(kind):
            for _ in range(100):
                state = kinds((await c.get("/api/document-index", params=params)).json())
                if state[kind]["state"] == "ready":
                    return
                await asyncio.sleep(.01)
            raise AssertionError(f"{kind} did not become ready")
        await wait_ready("markdown")
        result = await chat()
        assert selected[-1] and result["sources"][0]["path"] == "README.md"
        assert "[S1]" in result["answer"] and not steps
        await action("enable","json")
        await wait_ready("json")
        assert (await action("disable","json"))["markdown"]["state"] == "ready"
        assert not store.db.execute("SELECT 1 FROM doc_json_batches").fetchone()
        assert all(not t["enabled"] for t in (await action("clear",None)).values())
        await chat()
        assert selected[-1] is False and store.files(META["id"])
    store.close()



async def test_cancel_persists_across_restart_and_clear_survives_sync(tmp_path):
    store = Store(tmp_path/"state.db")
    repo = store.save_repository(META, FILES)
    service = DocumentIndexes(HybridRetrieval(store, FakeEmbedder()))
    service.prepare(repo)
    oid = service.view(repo)["types"]
    oid = next(t["operationId"] for t in oid if t["kind"] == "markdown")
    service.change(repo,"cancel","markdown")
    await service.close()
    from repopilot.operations import timeline
    events = timeline(store.db, oid)
    assert [(e["event"], e.get("outcome")) for e in events] == [("index.queued", None), ("index.finished", "cancelled")]
    restarted = DocumentIndexes(HybridRetrieval(store, FakeEmbedder()))
    restarted.prepare(repo)
    restarted.resume(repo)
    assert not restarted.tasks
    restarted.change(repo,"clear",None)
    updated = store.save_repository({**META,"sha":"two"}, FILES)
    restarted.prepare(updated)
    assert not restarted.tasks and all(not t["enabled"] for t in restarted.view(updated)["types"])
    store.close()
