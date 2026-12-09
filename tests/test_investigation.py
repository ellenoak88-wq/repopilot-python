from conftest import investigation_transport, running_client, run_chat
import json

import httpx
import pytest

from repopilot.legacy_agent import ask_agent
from repopilot.investigation import Investigation
from repopilot.server import create_app
from repopilot.store import Store


@pytest.mark.parametrize("repeat_plan", [False, True])
async def test_stalled_helm_plan_recovers_a_real_read_before_submission(repeat_plan):
    """Replay a duplicate plan and a text reply with no read, then cite only a delivered excerpt."""
    from conftest import provider_reply
    count = 0
    plan = ("plan_search", {"facts": [{"fact": "项目定位", "terms": ["managing Charts"]}]})
    def provider(request):
        nonlocal count
        body = json.loads(request.content)
        count += 1
        if count == 1 or (repeat_plan and count == 2):
            return provider_reply(plan)
        if count == (3 if repeat_plan else 2):
            return httpx.Response(200, json={"choices": [{"message": {"content": "已找到相关位置。"}}]})
        history = body["messages"]
        if not repeat_plan:
            assert body["tool_choice"] == "auto" and any(t["function"]["name"] == "read_file" for t in body["tools"])
        assert any("1: Helm is for managing Charts" in str(m.get("content")) and "S1" in str(m.get("content"))
                   for m in history)
        return provider_reply(("review_facts", {"findings": [{"fact": 1, "finding": "Helm 管理 Chart。",
                               "evidence": [{"source": "S1", "startLine": 1, "endLine": 1}]}]}))

    result = await ask_agent(repo={"id": "helm/helm", "sha": "a", "demo": True},
                             files=[{"path": "README.md", "content": "Helm is for managing Charts"}],
                             question="介绍项目", config={"model": "deepseek-flash", "key": "test", "base": "https://fixture.invalid"},
                             transport=investigation_transport(provider))
    assert "[S1]" in result["answer"]
    assert not any(t.get("failed") for t in result["trace"] if t.get("tool") == "plan_search")


def test_unverified_diagnostic_is_not_published_as_the_answer():
    inquiry = Investigation([], lambda s: s, lambda *a, **kw: None)
    inquiry.facts = ["项目定位"]
    row = {"fact": 1, "finding": "本轮阶段无法读取原文，已读编号为空", "evidence": []}
    with pytest.raises(ValueError):
        inquiry.review([row])
    inquiry.review([row])
    answer = inquiry.answer()
    assert "已读编号" not in answer and "本轮阶段" not in answer
    assert row["finding"] in inquiry.reasons.values()


@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-6.2-sol"])
@pytest.mark.parametrize("outcome", ["accepted", "ignored", "unsupported"])
async def test_last_search_result_reaches_bounded_submission(model, outcome):
    """Reproduce the Helm round-12 read against both wire protocols without contacting a provider."""
    responses = model == "gpt-6.2-sol"
    requests = []
    path = "cmd/helm/helm.go"
    marker = "runHelmFromLastRead()"

    def provider(request):
        body = json.loads(request.content)
        requests.append(body)
        n = len(requests)
        tools = [t.get("function", t)["name"] for t in body["tools"]]
        if n == 1:
            name, args = "plan_search", {"facts": [{"fact": "入口", "terms": ["runHelm"]}]}
        elif n < 12:
            name, args = "search_lines", {"fact": 1, "terms": ["runHelm"]}
        elif n == 12:
            assert "read_file" in tools
            name, args = "read_file", {"fact": 1, "path": path, "start": 25, "end": 60}
        else:
            assert n <= 14
            assert tools == ["review_facts"]
            choice = body["tool_choice"]
            if n == 14 and outcome == "unsupported":
                assert choice == "auto"
            else:
                assert choice.get("function", choice)["name"] == "review_facts"
            history = body["input" if responses else "messages"]
            assert "review_facts" in history[-1]["content"]
            results = [json.loads(m.get("output", m.get("content"))) for m in history
                       if m.get("role") == "tool" or m.get("type") == "function_call_output"]
            assert any(marker in r.get("text", "") and r.get("id") == "S1" for r in results if isinstance(r, dict))
            if outcome == "unsupported" and n == 13:
                return httpx.Response(400, json={"error": {"message": "tool_choice not supported"}})
            if outcome == "ignored":
                if n == 14:
                    return httpx.Response(200, json={"output": [{"type": "message", "content": [{"text": "跳过提交"}]}]}
                                          if responses else {"choices": [{"message": {"content": "跳过提交"}}]})
                name, args = "read_file", {"fact": 1, "path": path, "start": 25}
            else:
                name, args = "review_facts", {"findings": [{"fact": 1, "finding": "找到了入口。",
                    "evidence": [{"source": "S1", "startLine": 25, "endLine": 25}]}]}
        call = {"name": name, "arguments": json.dumps(args)}
        if responses:
            return httpx.Response(200, json={"output": [{"type": "function_call", "call_id": str(n), **call}]})
        from conftest import provider_reply
        return provider_reply((name, args))

    result = await ask_agent(repo={"id": "helm/helm", "sha": "test", "demo": True},
                             files=[{"path": path, "content": "\n" * 24 + marker}], question="入口在哪？",
                             config={"model": model, "key": "test", "base": "https://test.invalid"},
                             transport=investigation_transport(provider))
    assert len(requests) == (13 if outcome == "accepted" else 14)
    if outcome == "ignored":
        assert result["answer"] == "本次未完成结论提交。"
    else:
        assert marker in result["answer"] and "[S1]" in result["answer"]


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
    calls.extend([retry_read, missing])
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
            assert "第 2 项缺少证据" in messages[-1]["content"]
        message = {"tool_calls": [{"id": str(len(messages)), "type": "function",
                   "function": {"name": name, "arguments": json.dumps(args)}}]}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async def agent(**kwargs):
        assert "chunks" not in kwargs
        kwargs["config"] = {"key": "fixture", "model": "gpt-4.1-mini", "base": "https://model.test"}
        return await ask_agent(**kwargs, transport=investigation_transport(provider))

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
        assert "尚未确认的事项" in result["answer"] and "部署的实际值" in result["answer"]
        assert result["appRelease"] == store.history(repo["id"])[-1]["appRelease"]
        assert next(replies, None) is None
        assert [t["remaining"] for t in result["trace"] if t["label"] == "回答校验未通过"] == [3, 2]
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
    assert "`run myapp` [S1]" in answer and "- 当前内存" in answer


async def test_four_invalid_submissions_end_with_verified_sibling_and_validation_reason():
    from conftest import provider_reply
    submitted = 0
    def provider(request):
        nonlocal submitted
        messages = json.loads(request.content)["messages"]
        if messages[-1]["role"] == "user":
            return provider_reply(("plan_search", {"facts": [{"fact": label, "terms": ["marker"]}
                                                              for label in ("入口", "配置")]}))
        if messages[-1]["tool_call_id"] == "plan_search":
            return provider_reply(("read_file", {"fact": 1, "path": "main", "start": 1}))
        submitted += 1
        assert submitted <= 4
        rows = [{"fact": 2, "finding": "配置", "evidence": [{"source": "S1", "startLine": 9, "endLine": 9}]}]
        if submitted == 1:
            rows.append({"fact": 1, "finding": "启动入口", "evidence": [{"source": "S1", "startLine": 1, "endLine": 1}]})
        return provider_reply(("review_facts", {"findings": rows}))

    result = await ask_agent(repo={"id": "demo", "sha": "a", "demo": True},
                             files=[{"path": "main", "content": "marker"}], question="入口与配置",
                             config={"model": "fixture", "key": "test", "base": "https://test.invalid"},
                             transport=investigation_transport(provider))
    assert submitted == 4 and "[S1]" in result["answer"]
    assert "- 配置" in result["answer"] and "请重选" not in result["answer"]
    assert any("1–1" in t["detail"] for t in result["trace"] if t["label"] == "引文校验未通过")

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
                             transport=investigation_transport(provider))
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
                             transport=investigation_transport(provider))
    assert result["evidenceSnapshot"]["citedIds"] == ["S2"]
    source = result["sources"][1]
    assert (source["start"], source["end"], source["text"]) == (4, 4, '    limit = "x  y"')
