import json
from contextlib import closing
from types import SimpleNamespace

from repopilot.hybrid import HybridRetrieval
from repopilot.serena_search import search_symbols, symbol_documents
from repopilot.store import Store


def test_symbol_results_use_real_bounds_and_promote_the_exact_declaration():
    files = [dict(path="a.go", content="package sample\nfunc Caller(){ Foo() }\nfunc Foo() {}")]
    docs = symbol_documents(files, {"a.go": [(2, 2, "Caller"), (3, 3, "Foo"), (4, 5, "Invalid")]})
    hits, exact = search_symbols(docs, "Foo Caller", ["Foo"], 2)
    assert exact and [h["scope"] for h in hits] == ["Foo", "Caller"]
    assert (hits[0]["start"], hits[0]["end"], hits[0]["text"]) == (3, 3, "func Foo() {}")
    assert not search_symbols(docs, "Caller", ["Other"], 2)[1]


async def test_source_only_serena_route_reloads_snapshot_and_preserves_other_routes(tmp_path):
    with closing(Store(tmp_path / "repo.db")) as store:
        files = [dict(path="a.go", content="package sample\nconst UniqueSetting = 9\nfunc Foo() {}"),
                 dict(path="b.py", content="def Foo(): pass"),
                 dict(path="config.yaml", content="Foo: true")]
        repo = store.save_repository(dict(id="test/r", sha="one", demo=True), files)
        engine = HybridRetrieval(store, SimpleNamespace(name="offline", identity="test-embedder"))
        chunks = store.chunks(repo["id"])
        async def lookup(q, scope="a.go"):
            return await engine.retrieve(repo, chunks, q, path_filter=scope)

        assert (await lookup("Foo"))["items"][0]["channels"] == ["grep"]
        folder = tmp_path / "serena"
        folder.mkdir()
        (folder / (repo["indexVersion"] + ".json")).write_text(json.dumps(dict(schema=1, indexVersion=repo["indexVersion"],
                symbols=[dict(path="a.go", name="Foo", start=3, end=3)])), encoding="utf8")
        exact = await lookup("Foo")
        assert exact.get("priority") == "serena" and exact.get("activeChannels") == ["serena"]
        assert exact["items"][0]["serenaRank"] == 1 and exact["items"][0]["start"] == 3
        assert not (await lookup("UniqueSetting"))["items"]  # Indexed files cannot silently re-enter grep.
        assert (await lookup("Foo", "b.py"))["items"][0]["channels"] == ["grep"]
        assert "grep" in (await lookup("Foo", "config.yaml"))["items"][0]["channels"]
        repo = store.save_repository({**repo, "sha": "two"}, files)
        chunks = store.chunks(repo["id"])
        assert (await lookup("Foo")).get("activeChannels") == ["grep"]
