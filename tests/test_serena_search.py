import json
from contextlib import closing
from types import SimpleNamespace

from repopilot.hybrid import HybridRetrieval
from repopilot.serena_search import explicit_names, named_definitions, search_symbols, symbol_documents
from repopilot.store import Store


def test_symbol_results_use_real_bounds_and_promote_the_exact_declaration():
    files = [dict(path="a.go", content="package sample\nfunc Caller(){ Foo() }\nfunc Foo() {}")]
    docs = symbol_documents(files, {"a.go": [(2, 2, "Caller"), (3, 3, "Foo"), (4, 5, "Invalid")]})
    hits, exact = search_symbols(docs, "Foo Caller", ["Foo"], 2)
    assert exact and [h["scope"] for h in hits] == ["Foo", "Caller"]
    assert (hits[0]["start"], hits[0]["end"], hits[0]["text"]) == (3, 3, "func Foo() {}")
    assert not search_symbols(docs, "Caller", ["Other"], 2)[1]


async def test_auto_route_keeps_grep_and_prefers_only_explicit_definitions(tmp_path):
    with closing(Store(tmp_path / "repo.db")) as store:
        files = [dict(path="a.go", content="package sample\nconst UniqueSetting = 9\nfunc Foo() {}\nfunc use() { Foo() }"),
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
        assert exact.get("priority") == "serena" and exact.get("activeChannels") == ["grep", "serena"]
        assert exact["items"][0]["serenaRank"] == 1 and exact["items"][0]["start"] == 3
        assert any("use()" in h["text"] and "grep" in h["channels"] for h in exact["items"])
        for q in ("配置键 UniqueSetting", "配置键 Foo", "调用日志里出现了什么错误？", "unknownSymbol()"):
            assert (await lookup(q)).get("activeChannels") == ["grep"]
        assert (await lookup("UniqueSetting"))["items"][0]["channels"] == ["grep"]
        followup = await engine.retrieve(repo, chunks, "它在哪里被调用？", previous_question="函数 Foo", path_filter="a.go")
        assert followup.get("activeChannels") == ["grep"]
        assert (await lookup("Foo", "b.py"))["items"][0]["channels"] == ["grep"]
        assert "grep" in (await lookup("Foo", "config.yaml"))["items"][0]["channels"]
        repo = store.save_repository({**repo, "sha": "two"}, files)
        chunks = store.chunks(repo["id"])
        assert (await lookup("Foo")).get("activeChannels") == ["grep"]


def test_definition_mentions_distinguish_identifiers_from_prose_and_paths():
    for query in ("函数 runCLI 的行为", "runCLI 在哪里定义", "`runCLI()` 怎么用", "function runCLI", "runCLI()"):
        assert explicit_names(query) == {"runCLI"}
    for query in ("Close 的实现在哪里？", "where is Close defined?", "func Close", "Close 是如何实现的？"):
        assert explicit_names(query) == {"Close"}
    for query in ("CLI 状态如何读取", "路径 cmd/runCLI.go", "环境变量 runCLI", "配置键 `runCLI`",
                  "报错：runCLI failed", "日志里写着 `failed in runCLI`", "runCLI=value"):
        assert not explicit_names(query)


def test_qualified_names_only_return_matching_package_or_receiver():
    files = [dict(path="a.go", content="package jobs\nfunc (r *Runner) Run() {}\nfunc (s *State) Run() {}\nfunc Setup() {}")]
    docs = symbol_documents(files, {"a.go": [(2, 2, "Run"), (3, 3, "Run"), (4, 4, "Setup")]})
    for name, expected in [("Runner.Run", [2]), ("jobs.State.Run", [3]), ("Run", [2, 3]),
                           ("jobs.Setup", [4]), ("wrong.Setup", []), ("runner.Run", [])]:
        assert [h["start"] for h in named_definitions(docs, explicit_names(name), 5)] == expected
