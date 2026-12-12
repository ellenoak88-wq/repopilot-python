"""Regression coverage for the boundary between investigation and final writing."""
import json

import httpx
import pytest

from conftest import provider_reply
from repopilot.agent import ask_agent
from repopilot.context_budget import policy
from repopilot.investigation import Investigation
from repopilot.writing_evidence import related_proofs


CALLER = "def handle(value):\n    return apply_policy(value)"
DEFS = ("def apply_policy(value):\n    return check_limit(value)\n\n"
        "def check_limit(value):\n    return value <= 16\n\n"
        "def unrelated():\n    return 'do not forward'")
FILES = [{"path": "app.py", "content": CALLER}, {"path": "policy.py", "content": DEFS}]
CONFIG = {"key": "fixture", "model": "deepseek-flash", "base": "https://test.invalid"}
SUBMISSION = {"fact": 1, "finding": "入口调用 apply_policy", "evidence": [
    {"source": "S1", "startLine": 2, "endLine": 2}]}


@pytest.mark.parametrize("mode", ["ok", "retry", "reject", "fallback"])
async def test_writer_cites_read_definitions_without_broadening_fallback(mode):
    """A caller-only submission can cite checked definitions but not a neighboring unread claim."""
    calls = iter([
        ("plan_search", {"facts": [{"fact": "限制是多少", "terms": ["handle"]}]}),
        ("read_file", {"fact": 1, "path": "app.py", "start": 1}),
        ("read_file", {"fact": 1, "path": "policy.py", "start": 1}),
        ("review_facts", {"findings": [SUBMISSION]}),
    ])
    drafts = []

    def provider(request):
        body = json.loads(request.content)
        if "tools" in body:
            return provider_reply(next(calls))
        drafts.append(body["messages"][-1]["content"])
        if mode == "fallback":
            return httpx.Response(422)
        text = "上限为 16 [S5]"
        if mode == "reject" or (mode == "retry" and len(drafts) == 1):
            text = "不应通过 [S2]"
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})

    result = await ask_agent(repo={"id": "a/b", "demo": True, "sha": "abc"}, files=FILES,
                             question="上限是多少？请引用", config=CONFIG, context_policy=policy(CONFIG),
                             transport=httpx.MockTransport(provider))
    assert len(drafts) == (2 if mode in ("retry", "reject") else 1)
    for draft in drafts:
        assert "[S3] app.py 第 2–2 行" in draft
        assert "[S4] policy.py 第 1–2 行" in draft
        assert "[S5] policy.py 第 4–5 行" in draft and "return value <= 16" in draft
        assert "do not forward" not in draft
    record = result["investigationRecord"]
    assert [p["source"] for p in record["facts"][0]["evidence"]] == ["S3"]
    if mode in ("reject", "fallback"):
        assert result["evidenceSnapshot"]["citedIds"] == ["S3"]
        assert "supplementalEvidence" not in record
        assert "入口调用" in result["answer"]
    else:
        assert result["evidenceSnapshot"]["citedIds"] == ["S5"]
        proof, = record["supplementalEvidence"]
        assert proof["source"] == "S5" and proof["readSource"] == "S2"
        assert proof["quote"] == "def check_limit(value):\n    return value <= 16"
        assert result["trace"][-1]["relatedIds"] == ["S5"]


async def test_definition_budget_visibility_and_ambiguous_names():
    """Respect actual displayed lines, including gaps after compaction and unshown tool results."""
    sources = []

    def cite(chunk):
        source = dict(chunk, id=f"S{len(sources)+1}")
        sources.append(source)
        return source

    inv = Investigation([*FILES, {"path": "other.py", "content": DEFS}], cite, lambda *a, **kw: None)
    inv.visible_lines = {}
    inv.facts = ["限制是多少"]
    for path in ("app.py", "policy.py", "other.py"):
        await inv.run("read_file", {"fact": 1, "path": path, "start": 1})
    inv.note_visible("S1", [1, 2])
    inv.review([SUBMISSION])
    assert not related_proofs(inv, 2400)
    inv.note_visible("S2", [1, 2, 4])
    assert not related_proofs(inv, 1)
    proof, = related_proofs(inv, 2400)
    assert proof["readSource"] == "S2" and proof["endLine"] == 2
    inv.note_visible("S3", [1, 2])
    assert not related_proofs(inv, 2400)


async def test_go_caller_and_cross_file_definition_preserve_absolute_lines():
    """A narrowed Go caller may reach an already displayed helper through a second definition."""
    files = [{"path": "run.go", "content": "package main\nfunc run() { prepare() }"},
             {"path": "prepare.go", "content": "package main\n\nfunc prepare() {\n    reserve()\n}\n\nfunc reserve() {\n    pool.Lock()\n}"}]
    seen = []

    def cite(chunk):
        seen.append(chunk)
        return dict(chunk, id=f"S{len(seen)}")

    inv = Investigation(files, cite, lambda *a, **kw: None)
    inv.facts = ["怎样准备"]
    inv.visible_lines = {}
    for path, start in [("run.go", 2), ("prepare.go", 3)]:
        source = await inv.run("read_file", {"fact": 1, "path": path, "start": start})
        inv.note_visible(source["id"], range(start, source["end"] + 1))
    inv.review([{**SUBMISSION, "finding": "调用 prepare"}])
    extras = related_proofs(inv, 2400)
    assert [(p["startLine"], p["endLine"]) for p in extras] == [(3, 5), (7, 9)]
    assert "pool.Lock()" in extras[-1]["quote"]


async def test_supplement_has_a_global_limit_and_never_follows_a_third_hop():
    """No amount of spare input space admits all neighboring or transitive definitions."""
    code = "\n".join(f"def step{i}():\n    return step{i+1}()" for i in range(8))
    seen = []

    def cite(chunk):
        seen.append(chunk)
        return dict(chunk, id=f"S{len(seen)}")

    inv = Investigation([{"path": "steps.py", "content": code}], cite, lambda *a, **kw: None)
    inv.facts = ["如何调用"]
    await inv.run("read_file", {"fact": 1, "path": "steps.py", "start": 1})
    inv.review([{**SUBMISSION, "finding": "调用 step1"}])
    assert [p["startLine"] for p in related_proofs(inv, 100000)] == [3, 5]
    inv.findings[0]["evidence"][0]["quote"] = "\n".join(f"step{i}()" for i in range(8))
    assert len(related_proofs(inv, 100000)) == 4
