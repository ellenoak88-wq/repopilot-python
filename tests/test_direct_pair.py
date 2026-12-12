"""Offline checks for the isolated single-context experiment."""
import json
from unittest.mock import patch

import httpx
import pytest

from conftest import provider_reply
from eval.direct_compare import compare
from eval.direct_pair import DIRECT_PROMPT, REVISION, DirectInvestigation, score
from repopilot import agent
from repopilot.context_budget import policy
from repopilot.investigation import CitationRangeError, Investigation


async def test_direct_answer_rejects_unseen_lines_and_bad_markers_before_allocating():
    """Never publish a partial answer or create citations for a rejected submission."""
    allocated = []

    def cite(chunk):
        allocated.append(chunk)
        return dict(chunk, id=f"S{len(allocated)}")

    inv = DirectInvestigation([dict(path="a", content="a\nb\nc")], cite, lambda *a, **kw: None)
    inv.facts = ["说明"]
    inv.visible_lines = {}
    await inv.run("read_file", dict(fact=1, path="a", start=1))
    inv.note_visible("S1", [1, 3])
    proof = dict(source="S1", startLine=1, endLine=1)
    for draft in ("无引用", "无效 [E0]", "错误 [E2]", "混用 [E1] [S9]", "错误 [E1:1]"):
        with pytest.raises(CitationRangeError):
            await inv.run("review_facts", dict(answer=draft, evidence=[proof], insufficient=False))
    with pytest.raises(ValueError, match="尚未全部展示"):
        await inv.run("review_facts", dict(answer="正文 [E1][E2]", insufficient=False,
                                         evidence=[proof, dict(proof, endLine=3)]))
    assert len(allocated) == 1 and not inv.answer()
    await inv.run("review_facts", dict(answer="证据 [E1] 再次引用 [E1]", evidence=[proof], insufficient=False))
    assert inv.answer() == "证据 [S2] 再次引用 [S2]"
    assert allocated[-1]["text"] == "a"


@pytest.mark.parametrize("rejected", [0, 1, 4])
async def test_direct_arm_keeps_history_and_bounded_corrections_without_writer(rejected):
    """Use the production tool loop with fake HTTP and no second answer generation."""
    config = dict(key="fixture", base="https://test.invalid", model="deepseek-flash")
    sent = []

    def provider(request):
        body = json.loads(request.content)
        sent.append(body)
        assert body["tools"]
        if len(sent) == 1:
            return provider_reply(("plan_search", {"facts": [dict(fact="入口", terms=["start"])]}))
        if len(sent) == 2:
            return provider_reply(("read_file", dict(fact=1, path="README.md", start=1)))
        assert "start here" in str(body["messages"])
        assert "第一节" in str(body["messages"])
        line = 5 if len(sent)-2 <= rejected else 2
        return provider_reply(("review_facts", dict(answer="入口 [E1]", insufficient=False,
                              evidence=[dict(source="S1", startLine=line, endLine=line)])))

    with patch.object(agent, "Investigation", DirectInvestigation), patch.object(agent, "INSTRUCTIONS", DIRECT_PROMPT):
        result = await agent.ask_agent(repo=dict(id="a/b", sha="abc", demo=True), question="沿用刚才的格式",
                                       history=[dict(question="项目介绍", answer="## 第一节")],
                                       files=[dict(path="README.md", content="hello\nstart here")],
                                       config=config, context_policy=policy(config), compose_final=False,
                                       transport=httpx.MockTransport(provider))
    row = score(result, [])
    assert agent.Investigation is Investigation
    assert row["corrections"] == rejected and len(sent) == min(3 + rejected, 6)
    assert "组织最终回答" not in row["labels"]
    if rejected == 4:
        assert row["status"] == "empty" and not row["sources"]
    else:
        assert row["answer"] == "入口 [S2]" and row["sources"][0]["start"] == 2
        assert row["unknown"] == []


async def test_direct_arm_requires_explicit_abstention_when_evidence_is_empty():
    inv = DirectInvestigation([], lambda _: None, lambda *a, **kw: None)
    inv.facts = ["实际运行值"]
    with pytest.raises(ValueError):
        await inv.run("review_facts", dict(answer="无依据", evidence=[], insufficient=False))
    await inv.run("review_facts", dict(answer="需要部署数据", evidence=[], insufficient=True))
    assert inv.answer() == "需要部署数据"


def test_comparison_preserves_failures_and_checks_snapshot_lines(tmp_path):
    """Keep a failed turn out of paired costs without removing its expected evidence."""
    row: dict = dict(id="LF-013", revision=REVISION, question="入口", model="stub", effort="default",
               corpus="same", sha="abc", dataset="dev", required=1, status="error")
    for arm in ("baseline", "direct"):
        (tmp_path / arm).mkdir()
        row.update(arm=arm)
        if arm == "direct":
            row.update(status="ok", unknown=[], covered=[], sources=[dict(
                id="S1", path="a", text="实际原文", start=1, end=1)])
        (tmp_path / arm / "LF-013.json").write_text(json.dumps(row), encoding="utf8")
    groups = {"LF-013": [dict(any_of=[dict(path="b", start=1, end=1, sha256="abc")])]}
    result = compare(tmp_path, {"loopforge": {"a": "实际原文"}}, groups)
    assert result["common"] == []
    assert result["arms"]["baseline"]["required"] == 1
    assert result["arms"]["baseline"]["failed"] == ["LF-013"]
    with pytest.raises(ValueError, match="invalid source"):
        compare(tmp_path, {"loopforge": {"a": "其他原文"}}, groups)
