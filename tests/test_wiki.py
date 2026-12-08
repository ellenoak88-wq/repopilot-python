import json
import httpx

from conftest import DEMO
from repopilot.server import create_app
from repopilot.store import Store


async def test_wiki_lifecycle(tmp_path):
    filename = tmp_path / "wiki.db"
    store = Store(filename)
    meta = store.save_repository(DEMO["meta"], DEMO["files"])
    repo = meta["id"]
    other = store.save_repository({**DEMO["meta"], "id": "other/repo"}, DEMO["files"])["id"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store=store, port=3211)),
                                 base_url="http://127.0.0.1:3211") as client:
        entry = {"question": "入口？", "answer": "历史回答", "sources": []}
        with store.db:
            store.db.execute("INSERT INTO wiki_pages(id,repo,title,title_key,revision,updated_at) VALUES (?,?,?,?,?,?)",
                             ("old", repo, "旧专题", "旧专题", 1, "2026"))
            store.db.execute("INSERT INTO wiki_entries VALUES (?,?,?,?,?)", (repo, "old", 1, "old", json.dumps(entry)))
        for path in ("draft", "create", "merge"):
            assert (await client.post("/api/wiki/" + path, json={"repo": repo})).status_code == 404
        assert (await client.get("/api/wiki/detail", params={"repo": repo, "id": "old"})).json()["entries"] == [entry]
        deletion = {"repo": repo, "pageId": "old", "revision": 1}
        assert (await client.post("/api/wiki/delete", json={**deletion, "repo": other})).status_code == 400
        assert (await client.post("/api/wiki/delete", json={**deletion, "revision": 2})).status_code == 409
        assert (await client.post("/api/wiki/delete", json=deletion)).json() == {"deleted": "old"}
        assert (await client.get("/api/wiki", params={"repo": repo})).json() == []
    store.close()
