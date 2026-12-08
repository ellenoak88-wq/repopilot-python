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
                    {"fact": 1, "finding": "最多 16", "evidence": [{"source": "S2", "quote": "value < 16"}]},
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
                            {"source": "S1", "quote": "return check_limit(value)"},
                            {"source": "S2", "quote": "value <= 16"},
                        ],
                    },
                    {"fact": 2, "finding": "缺少部署数据", "evidence": []},
                ]
            },
        ),
    ]
    replies = iter(calls)

    def provider(request):
        body = json.loads(request.content)
        messages = body["messages"]
        if "tools" not in body:
            assert "传入对象" in messages[0]["content"]
            message = {"content": json.dumps({"findings": [calls[-1][1]["findings"][0]]})}
        else:
            name, args = next(replies)
            if name == "plan_search":
                assert [t["function"]["name"] for t in body["tools"]] == ["plan_search"]
            elif name == "search_lines":
                assert "return check_limit(value)" in messages[-1]["content"]
            elif name == "read_file":
                assert args["path"] in messages[-1]["content"]
                assert '"id": "S' not in messages[-1]["content"]
            elif args["findings"][0]["evidence"][0]["source"] == "S1":
                assert "逐字" in messages[-1]["content"]
            message = {
                "tool_calls": [
                    {
                        "id": str(len(messages)),
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                ]
            }
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async def agent(**kwargs):
        assert kwargs["investigate"] and not kwargs["chunks"]
        kwargs["config"] = {"key": "fixture", "model": "gpt-4.1-mini", "base": "https://model.test"}
        return await ask_agent(**kwargs, transport=httpx.MockTransport(provider))

    def unexpected_chunks(*_):
        pytest.fail("The default chat accessed the chunk index")

    monkeypatch.setattr(store, "chunks", unexpected_chunks)
    try:
        app = create_app(store=store, agent=agent)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:3211"
        ) as client:
            response = await client.post(
                "/api/chat", json={"repo": repo["id"], "question": "启动的上限和实际部署值是多少？"}
            )
        assert response.status_code == 200
        result = response.json()
        assert [s["path"] for s in result["sources"]] == ["service.py", "policy.py"]
        assert [t["label"] for t in result["trace"] if t["label"] in ("核对事实", "证据不足")][-2:] == [
            "核对事实",
            "证据不足",
        ]
        assert "`value <= 16` [S2]" in result["answer"]
        assert "源码证据不足" in result["answer"]
        assert result["appRelease"] == store.history(repo["id"])[-1]["appRelease"]
        snapshot = result["evidenceSnapshot"]
        assert snapshot["citedIds"] == ["S1", "S2"]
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
    with pytest.raises(ValueError, match="逐字"):
        await inquiry.run(
            "review_facts",
            {
                "findings": [
                    {"fact": 1, "finding": "看到了第二行", "evidence": [{"source": "S1", "quote": "xxxx"}]}
                ]
            },
        )
    proof = {"fact": 1, "finding": "找到了文本", "evidence": [{"source": "a#L2", "quote": "first"}]}
    with pytest.raises(ValueError, match="逐字"):
        await inquiry.run("review_facts", {"findings": [proof]})
    proof["evidence"][0]["source"] = "a#L1"
    await inquiry.run("review_facts", {"findings": [proof]})
    assert inquiry.findings[0]["evidence"] == [{"source": "S1", "path": "a", "quote": "first"}]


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
                    {"fact": 1, "finding": "执行 myapp", "evidence": [{"source": "S1", "quote": "run myapp"}]}
                ]
            },
        )
    answer = inquiry.answer()
    assert "`run myapp` [S1]" in answer and "当前内存" in answer and "源码证据不足" in answer

async def test_finding_length_through_initial_review_and_independent_audit(monkeypatch):
    seq = iter(("S1", "S2"))
    inquiry = Investigation([{"path":"a", "content":"first"}, {"path":"b", "content":"second"}],
                            lambda source: {**source, "id": next(seq)}, lambda *a, **kw: None)
    inquiry.facts = ["如何操作"]
    for path in ("a", "b"):
        await inquiry.run("read_file", {"fact":1, "path":path, "start":1})
    proofs = [{"source":"S1", "quote":"first"}, {"source":"S2", "quote":"second"}]
    row = {"fact":1, "finding":"甲" * 1801, "evidence":proofs}
    with pytest.raises(ValueError, match="1800"):
        inquiry.review([row])
    row["finding"] = "甲" * 1800
    inquiry.review([row])
    async def model(*args, **kwargs):
        assert kwargs["max_tokens"] == 6500
        return {"findings":[row]}
    monkeypatch.setattr("repopilot.investigation.request_json", model)
    await inquiry.audit_links("如何操作", {}, None, None)
    assert inquiry.findings[0]["finding"] == row["finding"]
    row["finding"] += "乙"
    await inquiry.audit_links("如何操作", {}, None, None)
    assert "1800" in inquiry.findings[0]["audit_error"]

async def test_truncated_project_intro_audit_preserves_other_sections():
    files = [{"path": "guide.md", "content": "usage"}, {"path": "main.py", "content": "start"}]
    seq = iter(("S1", "S2"))
    inquiry = Investigation(files, lambda source: {**source, "id": next(seq)}, lambda *a, **kw: None)
    inquiry.facts = ["项目定位", "业务场景", "痛点", "架构", "使用形式", "输入和输出"]
    for file in files:
        await inquiry.run("read_file", {"fact": 1, "path": file["path"], "start": 1})
    proofs = [{"source": "S1", "quote": "usage"}, {"source": "S2", "quote": "start"}]
    inquiry.review([{"fact": i, "finding": "初审草稿", "evidence": proofs} for i in range(1, 7)])
    calls = []

    def provider(request):
        payload = json.loads(request.content)
        packet = json.loads(payload["messages"][1]["content"])
        ids = [fact["fact"] for fact in packet["facts"]]
        calls.append(ids)
        assert payload["max_tokens"] == (16000 if len(ids) == 1 else 6500)
        if len(ids) > 2 or 4 in ids:
            return httpx.Response(200, json={"choices": [{"finish_reason": "length"}]})
        rows = [{"fact": i, "finding": "已验证" + str(i), "evidence": proofs} for i in ids]
        if ids == [3]:
            rows.append({"fact": 4, "finding": "越界结论", "evidence": proofs})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"findings": rows})}}]})

    config = {"model": "deepseek-flash", "key": "fixture", "base": "https://test.invalid"}
    await inquiry.audit_links("介绍项目", config, httpx.MockTransport(provider), None)
    answer = inquiry.answer()
    assert calls == [[1, 2], [3, 4], [3], [4], [5, 6]]
    assert all("已验证" + str(i) in answer for i in (1, 2, 3, 5, 6))
    assert "输出长度" in inquiry.findings[3]["audit_error"]
    assert not inquiry.findings[3]["evidence"]
    assert all(text not in answer for text in ("初审草稿", "ModelOutputLimit", "越界结论"))

async def test_recover_intro_from_opened_files_when_all_initial_proofs_fail():
    sources = iter(("S1", "S2"))
    inv = Investigation([{"path": "SKILL.md", "content": "Keep decisions per stage."},
                         {"path": "scripts/index.py", "content": "return paths"}],
                        lambda source: {**source, "id": next(sources)}, lambda *args, **kwargs: None)
    inv.facts = ["业务场景", "架构"]
    for i, path in enumerate(inv.files, 1):
        await inv.run("read_file", {"fact": i, "path": path, "start": 1})
    bad = {"fact": 1, "finding": "未经验证", "evidence": [{"source": "S1", "quote": "absent"}]}
    with pytest.raises(ValueError):
        inv.review([bad, bad])
    calls = []
    def provider(req):
        data = json.loads(json.loads(req.content)["messages"][1]["content"])
        calls.append([f["fact"] for f in data["facts"]])
        assert {s["id"] for s in data["read_file"]} == {"S1", "S2"}
        reply = {"findings": [{"fact": 1, "finding": "按阶段保留决策。", "evidence": [{"source": "S1", "quote": "Keep decisions per stage."}]},
                              {"fact": 2, "finding": "函数返回路径。", "evidence": [{"source": "S2", "quote": "return paths"}]}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})
    await inv.audit_links("介绍项目", {"model":"deepseek-flash", "key":"fixture", "base":"https://test.invalid"},
                          httpx.MockTransport(provider), None)
    assert calls == [[1, 2]]
    assert "按阶段保留决策。" in inv.answer() and "[S2]" in inv.answer() and "本轮没有确认" not in inv.answer()


async def test_duplicate_or_invalid_fact_does_not_discard_later_valid_sibling():
    inv = Investigation([{"path":"README.md","content":"first\nsecond"}], lambda s:{**s,"id":"S1"}, lambda *a,**kw:None)
    inv.facts = ["第一项", "第二项"]
    await inv.run("read_file", {"fact":1,"path":"README.md","start":1})
    first = {"fact":1,"finding":"第一项", "evidence":[{"source":"S1","quote":"first"}]}
    second = {"fact":2,"finding":"第二项", "evidence":[{"source":"S1","quote":"second"}]}
    inv.review([first, first, {"fact":0}, second])
    assert [r["finding"] for r in inv.findings] == ["第一项","第二项"]

async def test_single_file_recovery_checks_only_missing_fact(monkeypatch):
    inv = Investigation([{"path":"README.md", "content":"start"}], lambda s:{**s, "id":"S1"}, lambda *a,**kw: None)
    inv.facts = ["已有结论", "未提交结论"]
    await inv.run("read_file", {"fact": 1, "path":"README.md", "start":1})
    with pytest.raises(ValueError, match="其余事实编号"):
        inv.review([{"fact": 1, "finding":"保留这一项", "evidence":[{"source":"S1","quote":"start"}]}])
    async def verify(messages, *args, **kwargs):
        assert [f["fact"] for f in json.loads(messages[1]["content"])["facts"]] == [2]
        return {"findings":[{"fact":2,"finding":"未记载部署状态", "evidence":[]}]}
    monkeypatch.setattr("repopilot.investigation.request_json", verify)
    await inv.audit_links("介绍项目", {}, None, None)
    assert "保留这一项" in inv.answer() and "未记载部署状态" in inv.answer()
