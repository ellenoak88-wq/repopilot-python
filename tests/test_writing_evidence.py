"""Regression coverage for the boundary between investigation and final writing."""
import json

import httpx
import pytest

from conftest import provider_reply
from repopilot.agent import ask_agent
from repopilot.context_budget import policy


CALLER = "def handle(value):\n    return apply_policy(value)"
DEFS = ("def apply_policy(value):\n    return check_limit(value)\n\n"
        "def check_limit(value):\n    return value <= 16\n\n"
        "def unrelated():\n    return 'do not forward'")
FILES = [{"path": "app.py", "content": CALLER}, {"path": "policy.py", "content": DEFS}]
CONFIG = {"key": "fixture", "model": "deepseek-flash", "base": "https://test.invalid"}
SUBMISSION = {"fact": 1, "finding": "入口调用 apply_policy", "evidence": [
    {"source": "S1", "startLine": 2, "endLine": 2}]}


@pytest.mark.parametrize("mode", ["ok", "retry", "reject", "fallback", "explicit"])
async def test_writer_only_cites_submitted_lines(mode):
    """Even after retries, a read definition reaches the writer only when explicitly submitted."""
    evidence = list(SUBMISSION["evidence"])
    if mode == "explicit":
        evidence.append({"source": "S2", "startLine": 4, "endLine": 5})
    calls = iter([
        ("plan_search", {"facts": [{"fact": "限制是多少", "terms": ["handle"]}]}),
        ("read_file", {"fact": 1, "path": "app.py", "start": 1}),
        ("read_file", {"fact": 1, "path": "policy.py", "start": 1}),
        ("review_facts", {"findings": [dict(SUBMISSION, evidence=evidence)]}),
    ])
    drafts = []

    def provider(request):
        body = json.loads(request.content)
        if "tools" in body:
            return provider_reply(next(calls))
        drafts.append(body["messages"][-1]["content"])
        if mode == "fallback":
            return httpx.Response(422)
        text = "上限为 16 [S4]" if mode == "explicit" else "入口调用 apply_policy [S3]"
        if mode == "reject" or (mode == "retry" and len(drafts) == 1):
            text = "不应通过 [S2]"
        return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})

    result = await ask_agent(repo={"id": "a/b", "demo": True, "sha": "abc"}, files=FILES,
                             question="上限是多少？请引用", config=CONFIG, context_policy=policy(CONFIG),
                             transport=httpx.MockTransport(provider))
    assert len(drafts) == (2 if mode in ("retry", "reject") else 1)
    for draft in drafts:
        assert "[S3] app.py 第 2–2 行" in draft
        assert ("return value <= 16" in draft) == (mode == "explicit")
        assert "return check_limit(value)" not in draft and "do not forward" not in draft
    record = result["investigationRecord"]
    expected = ["S3", "S4"] if mode == "explicit" else ["S3"]
    assert [p["source"] for p in record["facts"][0]["evidence"]] == expected
    assert "supplementalEvidence" not in record
    assert [r["sourceIds"] for r in result["trace"] if r["label"] == "撰写材料"] == [expected] * len(drafts)
    assert result["evidenceSnapshot"]["citedIds"] == [expected[-1]]
    assert len(result["sources"]) == 2 + len(expected)
    if mode in ("reject", "fallback"):
        assert "入口调用" in result["answer"]
