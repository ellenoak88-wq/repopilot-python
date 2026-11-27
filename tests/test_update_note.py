import httpx

from repopilot import update_note
from conftest import DEMO
from repopilot.server import create_app
from repopilot.store import Store
from repopilot.upstream import check_upstream


async def test_generated_once_and_hidden_per_session_and_version(tmp_path, monkeypatch):
    store = Store(tmp_path / "notes.db")
    repo = store.save_repository(dict(DEMO["meta"], demo=False, sha="a"*40), DEMO["files"])
    first = store.default_session(repo["id"])["id"]
    second = store.create_session(repo["id"])["id"]
    remote = "b"*40
    calls = []
    def github(request):
        if "/compare/" in request.url.path:
            calls.append("compare")
            return httpx.Response(200, json={"status": "ahead", "ahead_by": 3, "commits": [
                {"commit": {"message": "Handle a missing path"}}], "files": [
                {"filename": "lib/io.py", "status": "modified", "patch": "+return None"}]})
        return httpx.Response(200, json=[{"sha": remote}])
    async def author(messages, config, *args, **kwargs):
        assert config["model"] == "gpt-6.2-sol" and "lib/io.py" in messages[1]["content"]
        calls.append("model")
        return {"summary": "读取缺失的路径时返回空值。"}
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setattr(update_note, "request_json", author)
    transport = httpx.MockTransport(github)
    await check_upstream(store, repo["id"], transport)
    for _ in range(2):
        await update_note.generate_note(store, repo["id"], transport=transport)
    assert calls == ["compare", "model"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store=store)), base_url="http://localhost:3211") as client:
        params = {"repo": repo["id"], "session": first}
        async def read(session):
            return (await client.get("/api/session/update-note", params={**params,"session":session})).json()["note"]
        note = await read(first)
        assert note == await read(second) and note["count"] == 3
        assert note["summary"] == "读取缺失的路径时返回空值。" and note["url"].endswith(repo["sha"]+"..."+remote)
        assert (await client.post("/api/session/update-note/dismiss", json={**params, **note})).is_success
        assert await read(first) is None and await read(second) == note
        assert store.history(repo["id"], first) == []
        remote = "c"*40
        await check_upstream(store, repo["id"], transport)
        assert (await read(first))["head"] == remote
        monkeypatch.delenv("OPENAI_API_KEY")
        await update_note.generate_note(store, repo["id"], transport=transport)
        assert "lib/io.py" in (await read(first))["summary"]
        store.save_repository(dict(repo, sha=remote), DEMO["files"])
        assert await read(first) is None and await read(second) is None
    store.close()
