from conftest import running_client, run_chat
import json

import httpx
import pytest

from repopilot.agent import ask_agent
from repopilot.investigation import Investigation
from repopilot.server import create_app
from repopilot.store import Store


async def test_chat_follows_a_name_from_the_opened_caller(monkeypatch):
    store = Store(":memory:")
    files = [
        {"path": "service.py", "content": "def launch(value):\n    return check_limit(value)"},
        {"path": "policy.py", "content": "def check_limit(value):\n    return value <= 16"},
    ]
    repo = store.save_repository({"id": "test/project", "sha": "abc", "demo": True}, files)
    calls = [
        (
            "plan_search",
            {
                "facts": [
                    {"fact": "启动时允许的最大值", "terms": ["def launch"]},
                    {"fact": "部署的实际值", "terms": ["deployment"]},
                ]
            },
        ),
        ("read_file", {"fact": 1, "path": "service.py", "start": 1}),
        ("search_lines", {"fact": 1, "terms": ["def check_limit"]}),
        ("read_file", {"fact": 1, "path": "policy.py", "start": 1}),
        (
            "review_facts",
            {
                "findings": [
                    {"fact": 1, "finding": "最多 16", "evidence": [{"source": "S2", "startLine": 3, "endLine": 3}]},
                    {"fact": 2, "finding": "缺少部署数据", "evidence": []},
                ]
            },
        ),
        (
            "review_facts",
            {
                "findings": [
                    {
                        "fact": 1,
                        "finding": "最多 16",
                        "evidence": [
                            {"source": "S1", "startLine": 2, "endLine": 2},
                            {"source": "S2", "startLine": 2, "endLine": 2},
                        ],
                    },
                    {"fact": 2, "finding": "缺少部署数据", "evidence": []},
                ]
            },
        ),
    ]
    retry_read = ("read_file", {"fact": 2, "path": "policy.py", "start": 1})
    missing = ("review_facts", {"findings": [{"fact": 2, "finding": "缺少部署数据", "evidence": []}]})
    calls.insert(-1, retry_read)
    calls.extend([retry_read, missing, retry_read, missing])
    replies = iter(calls)

    def provider(request):
        body = json.loads(request.content)
        messages = body["messages"]
        assert "tools" in body
        name, args = next(replies)
        if name == "plan_search":
            assert [t["function"]["name"] for t in body["tools"]] == ["plan_search"]
        elif name == "search_lines":
            assert "return check_limit(value)" in messages[-1]["content"]
        elif name == "read_file" and args["fact"] == 2:
            assert "还可重新生成" in messages[-1]["content"]
            assert "需要 1 至 8 条" in messages[-1]["content"]
        message = {"tool_calls": [{"id": str(len(messages)), "type": "function",
                   "function": {"name": name, "arguments": json.dumps(args)}}]}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async def agent(**kwargs):
        assert "chunks" not in kwargs
        kwargs["config"] = {"key": "fixture", "model": "gpt-4.1-mini", "base": "https://model.test"}
        return await ask_agent(**kwargs, transport=httpx.MockTransport(provider))

    def unexpected_chunks(*_):
        pytest.fail("The default chat accessed the chunk index")

    monkeypatch.setattr(store, "chunks", unexpected_chunks)
    try:
        app = create_app(store=store, agent=agent)
        async with running_client(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:3211"
        ) as client:
            response = await run_chat(client, {"repo": repo["id"], "question": "启动的上限和实际部署值是多少？"}
            )
        assert response.status_code == 200
        result = response.json()
        assert [s["path"] for s in result["sources"][:2]] == ["service.py", "policy.py"]
        assert [t["label"] for t in result["trace"] if t["label"] in ("核对事实", "证据不足")][-2:] == [
            "核对事实",
            "证据不足",
        ]
        assert "return value <= 16` [S4]" in result["answer"]
        assert "源码证据不足" in result["answer"]
        assert result["appRelease"] == store.history(repo["id"])[-1]["appRelease"]
        assert next(replies, None) is None
        assert [t["remaining"] for t in result["trace"] if t["label"] == "回答校验未通过"] == [3, 2, 1, 0]
        snapshot = result["evidenceSnapshot"]
        assert snapshot["citedIds"] == ["S3", "S4"]
        assert any(r["tool"] == "grep" and r["path"] == "service.py" for r in snapshot["retrieved"])
        assert store.history(repo["id"])[-1]["evidenceSnapshot"] == snapshot
    finally:
        store.close()



async def test_read_ranges_only_cover_delivered_lines_and_snapshot_paths():
    inquiry = Investigation(
        [{"path": "a", "content": "first\n" + "x" * 9001}],
        lambda source: {"id": "S1", **source},
        lambda *args, **kwargs: None,
    )
    await inquiry.run("plan_search", {"facts": [{"fact": "定位文本", "terms": ["first"]}]})
    source = await inquiry.run("read_file", {"fact": 1, "path": "a", "start": 1, "end": 300})
    assert isinstance(source, dict)
    assert (source["text"], source["end"]) == ("first", 1)
    with pytest.raises(ValueError, match="快照"):
        await inquiry.run("read_file", {"fact": 1, "path": "../elsewhere", "start": 1})
    with pytest.raises(ValueError):
        await inquiry.run(
            "review_facts",
            {
                "findings": [
                    {"fact": 1, "finding": "看到了第二行", "evidence": [{"source": "S1", "startLine": 2, "endLine": 2}]}
                ]
            },
        )
    proof = {"fact": 1, "finding": "找到了文本", "evidence": [{"source": "a#L2", "startLine": 1, "endLine": 1}]}
    with pytest.raises(ValueError):
        await inquiry.run("review_facts", {"findings": [proof]})
    proof["evidence"][0]["source"] = "S1"
    await inquiry.run("review_facts", {"findings": [proof]})
    assert inquiry.findings[0]["evidence"][0]["quote"] == "first"


async def test_partial_review_retains_verified_facts_when_budget_ends():
    inquiry = Investigation(
        [{"path": "recipe", "content": "run myapp"}],
        lambda source: {"id": "S1", **source},
        lambda *args, **kwargs: None,
    )
    await inquiry.run(
        "plan_search",
        {"facts": [{"fact": "启动命令", "terms": ["run"]}, {"fact": "当前内存", "terms": ["memory"]}]},
    )
    await inquiry.run("read_file", {"fact": 1, "path": "recipe", "start": 1})
    with pytest.raises(ValueError, match="2: 当前内存"):
        await inquiry.run(
            "review_facts",
            {
                "findings": [
                    {"fact": 1, "finding": "执行 myapp", "evidence": [{"source": "S1", "startLine": 1, "endLine": 1}]}
                ]
            },
        )
    answer = inquiry.answer()
    assert "`run myapp` [S1]" in answer and "当前内存" in answer and "源码证据不足" in answer

async def test_finding_length_checked_for_all_facts():
    seq = iter(("S1", "S2"))
    inquiry = Investigation([{"path":"a", "content":"first"}, {"path":"b", "content":"second"}],
                            lambda source: {**source, "id": next(seq)}, lambda *a, **kw: None)
    inquiry.facts = ["如何操作"]
    for path in ("a", "b"):
        await inquiry.run("read_file", {"fact":1, "path":path, "start":1})
    proofs = [{"source":"S1", "startLine":1,"endLine":1}, {"source":"S2", "startLine":1,"endLine":1}]
    row = {"fact":1, "finding":"甲" * 1801, "evidence":proofs}
    with pytest.raises(ValueError, match="1800"):
        inquiry.review([row])
    row["finding"] = "甲" * 1800
    inquiry.review([row])
    assert inquiry.findings[0]["finding"] == row["finding"]


async def test_duplicate_or_invalid_fact_does_not_discard_later_valid_sibling():
    inv = Investigation([{"path":"README.md","content":"first\nsecond"}], lambda s:{**s,"id":"S1"}, lambda *a,**kw:None)
    inv.facts = ["第一项", "第二项"]
    await inv.run("read_file", {"fact":1,"path":"README.md","start":1})
    first = {"fact":1,"finding":"第一项", "evidence":[{"source":"S1","startLine":1,"endLine":1}]}
    second = {"fact":2,"finding":"第二项", "evidence":[{"source":"S1","startLine":2,"endLine":2}]}
    with pytest.raises(ValueError, match="编号未知或重复"):
        inv.review([first, first, {"fact":0}, second])
    inv.review([])
    assert [r["finding"] for r in inv.findings] == ["第一项","第二项"]

@pytest.mark.parametrize("model", ["gpt-6.2-sol", "deepseek-flash"])
async def test_third_revision_can_read_new_source_and_finish(model):
    files = [{"path": "a.md", "content": "See guide"}, {"path": "guide.md", "content": "run demo"}]
    def submit(source, line):
        return ("review_facts", {"findings": [{"fact": 1, "finding": "执行 run demo",
                                               "evidence": [{"source": source, "startLine": line, "endLine": line}]}]})
    sequence = [
        ("plan_search", {"facts": [{"fact": "如何开始", "terms": ["guide"]}]}),
        ("read_file", {"fact": 1, "path": "a.md", "start": 1}),
        submit("S1", 2),
        ("search_lines", {"fact": 1, "terms": ["run"]}),
        submit("S9", 1),
        ("read_file", {"fact": 1, "path": "guide.md", "start": 1}),
        submit("S2", 2),
        ("read_file", {"fact": 1, "path": "guide.md", "start": 1}),
        submit("S2", 1),
    ]
    seen = []
    def provider(request):
        payload = json.loads(request.content)
        assert payload["model"] == model
        index = len(seen)
        name, args = sequence[index]
        seen.append(name)
        responses = model == "gpt-6.2-sol"
        history = payload["input"] if responses else payload["messages"]
        if index in (3, 5, 7):
            detail = history[-1]["output" if responses else "content"]
            assert ("行号" if index != 5 else "编号") in detail
            assert f"还可重新生成 {(9-index)//2} 次" in detail
            assert "search_lines" in str(payload["tools"])
        call = {"name": name, "arguments": json.dumps(args)}
        if responses:
            return httpx.Response(200, json={"output": [{"type": "function_call", "call_id": str(index), **call}]})
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [
            {"id": str(index), "type": "function", "function": call}]}}]})
    result = await ask_agent(repo={"id": "demo", "sha": "a", "demo": True}, files=files,
                             question="列出 85 个技能和 16 个斜杠命令", config={
                                 "model": model, "key": "test", "base": "https://test.invalid"},
                             transport=httpx.MockTransport(provider))
    assert seen == [name for name, _ in sequence]
    assert result["evidenceSnapshot"]["citedIds"] == ["S2"]
    assert "执行 run demo" in result["answer"]
    assert next(t["facts"] for t in result["trace"] if t["label"] == "拆解问题") == ["如何开始"]

async def test_exact_lines_preserve_whitespace_and_can_be_reselected_without_reading_again():
    files = [{"path": "x.py", "content": 'ignored\n    limit = "x  y"\nignored\n    limit = "x  y"'}]
    calls = iter([("plan_search", {"facts": [{"fact": "配置", "terms": ["limit"]}]}),
                  ("read_file", {"fact": 1, "path": "x.py", "start": 2}),
                  ("review_facts", {"findings": [{"fact": 1, "finding": "保留缩进", "evidence": [
                      {"source": "S1", "startLine": 5, "endLine": 5}]}]}),
                  ("review_facts", {"findings": [{"fact": 1, "finding": "保留缩进", "evidence": [
                      {"source": "S1", "startLine": 4, "endLine": 4}]}]})])
    def provider(req):
        messages = json.loads(req.content)["messages"]
        name, args = next(calls)
        if name == "review_facts" and messages[-1]["role"] == "tool":
            previous = json.loads(messages[-1]["content"])
            if "error" in previous:
                assert "直接" in previous["error"]
            else:
                assert previous["text"].startswith('2:     limit = "x  y"')
        from conftest import provider_reply
        return provider_reply((name, args))
    result = await ask_agent(repo={"id":"demo","sha":"a","demo":True}, files=files, question="配置",
                             config={"model":"fixture","key":"test","base":"https://test.invalid"},
                             transport=httpx.MockTransport(provider))
    assert result["evidenceSnapshot"]["citedIds"] == ["S2"]
    source = result["sources"][1]
    assert (source["start"], source["end"], source["text"]) == (4, 4, '    limit = "x  y"')
