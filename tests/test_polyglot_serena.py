import json
from contextlib import closing
from types import SimpleNamespace

from repopilot.completion import complete, load_index
from repopilot.hybrid import HybridRetrieval
from repopilot.serena_languages import index_path
from repopilot.serena_search import explicit_names
from repopilot.store import Store


def test_javascript_identifiers_keep_dollar_and_private_prefixes():
    assert explicit_names("Cache.#fetch() 怎样工作？") == {"Cache.#fetch"}
    assert explicit_names("$resolve()") == {"$resolve"}
    assert not explicit_names("路径 src/$resolve.js")


async def test_mixed_snapshot_prefers_named_methods_and_keeps_other_sources(tmp_path):
    files = [
        dict(path="api.py", content="class Cache:\n    def fetch(self):\n        return 5"),
        dict(path="lib.ts", content="class Store {\n fetch() {\n  return 2;\n }\n}"),
        dict(path="other.go", content="package g\nfunc Fetch() {}"),
    ]
    with closing(Store(tmp_path/"db")) as store:
        repo = store.save_repository(dict(id="demo/mixed", sha="one"), files)
        engine = HybridRetrieval(store, SimpleNamespace(name="offline", identity="test"))
        chunks = store.chunks(repo["id"])
        version = repo["indexVersion"]
        folder = tmp_path/"serena"
        folder.mkdir()
        for kind, path, end, name in [("go", "other.go", 2, "Fetch"), ("python", "api.py", 3, "Cache.fetch"),
                                      ("typescript", "lib.ts", 4, "Store.fetch")]:
            index_path(folder, version, kind).write_text(json.dumps(dict(schema=1, indexVersion=version,
                symbols=[dict(path=path, start=2, end=end, name=name)])), encoding="utf8")
        for name, path in [("Cache.fetch", "api.py"), ("Store.fetch", "lib.ts")]:
            match = await engine.retrieve(repo, chunks, name+"() 如何实现？")
            assert match.get("priority") == "serena" and match["items"][0]["path"] == path
            assert "activeChannels" in match and "grep" in match["activeChannels"]
        behavior = await engine.retrieve(repo, chunks, "缓存失效后会返回什么？")
        assert "activeChannels" in behavior and "serena" not in behavior["activeChannels"]
        symbols = load_index(tmp_path, version)
        sources = {f["path"]: f["content"] for f in files}
        for path in ("api.py", "lib.ts"):
            hits, added = complete([dict(path=path, start=3, end=3, text=sources[path].splitlines()[2])], sources, symbols)
            assert added > 0 and hits[0]["start"] == 2
            end = hits[0]["end"]
            assert isinstance(end, int)
            assert hits[0]["text"] == "\n".join(sources[path].splitlines()[1:end])
        index_path(folder, version, "typescript").write_text("{}", encoding="utf8")
        assert set(load_index(tmp_path, version)) == {"api.py", "other.go"}
        fallback = await engine.retrieve(repo, chunks, "Store.fetch() 如何实现？")
        assert "activeChannels" in fallback
        assert "serena" not in fallback["activeChannels"] and "grep" in fallback["activeChannels"]
