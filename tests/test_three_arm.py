"""Offline regression checks for the cross-repository ablation and blinded reporting."""
from collections import Counter

import pytest

from eval.cross_repo import frozen_writer as fw
from eval.cross_repo.three_review import assign, checked, counts


def test_balanced_per_case_blind_order_and_scoring():
    """A failed answer stays in n, and a correct answer may have incomplete support."""
    key = assign([dict(id=i) for i in range(25)])
    assert all(set(v) == set("ABC") for v in key.values())
    for slot in range(3):
        assert set(Counter(v[slot] for v in key.values()).values()) == {8, 9}
    scores = counts(["22221", "22222", "00000", "12222"])
    assert (scores["n"], scores["content"], scores["supported"]) == (4, 2, 1)
    with pytest.raises(ValueError):
        counts(["00003"])


def test_unmatched_inputs_and_wrong_source_lines_fail():
    """Never silently mix histories or score an excerpt from another revision."""
    source = dict(id="S1", path="a", start=1, end=1, text="line")
    row = dict(id="case", sha="1", corpus="2", revision="3", question="q", parent=None,
               repo="r", effort="default", model="test", historyHash="h", sources=[source])
    rows = {a: dict(row, arm=a) for a in "ABC"}
    checked(dict(id="case"), rows, {"a": "line"})
    with pytest.raises(ValueError):
        checked(dict(id="case"), rows, {"a": "wrong"})
    rows["B"]["historyHash"] = "other"
    with pytest.raises(ValueError):
        checked(dict(id="case"), rows, {"a": "line"})


async def test_two_writers_share_investigation_and_exclude_extra(monkeypatch):
    """Run A's investigation once, disallow its extra ID in B, and account for writer retries."""
    config = dict(model="deepseek-flash", base="https://test.invalid", key="fake")
    args = dict(question="q", config=config, context_policy=dict(input=10000, output=1000))
    calls = []
    refs = [dict(source="S1", path="a", startLine=1, endLine=1, quote="first")]
    shared = dict(fact=1, finding="answer", evidence=refs)
    sources = [dict(id=f"S{n}", path="a", start=n, end=n, text=t)
               for n, t in enumerate(["first", "extra"], 1)]

    async def mock_compose(endpoint, packet, config, transport, retry, allowed, require_citations):
        calls.append(allowed)
        if len(calls) > 1:
            assert "extra" not in packet["messages"][1]["content"]
        return dict(usage=dict(prompt_tokens=10, completion_tokens=3), draft="ok [S1]",
                    repairable=True, reason="retry" if len(calls) == 2 else "")

    async def investigation(**kw):
        assert not calls
        endpoint, packet = fw.agent.writing_packet("q", ["fact"], [shared], config, 1000,
                                                    fw.agent.AnswerRequirements("", False), "")
        fw._STATE.get()["fallback"] = "fallback"
        await fw.agent.compose_answer(endpoint, packet, config, None, None, ["S1", "S2"], False)
        return dict(answer="ok [S2]", sources=sources, toolCalls=2,
                    usage=dict(input=110, output=13, requests=2, reportedRounds=2,
                               cacheReports=0, cachedInput=0, cacheReportedInput=0),
                    trace=[dict(label="撰写材料", submittedIds=["S1"], relatedIds=["S2"])])

    monkeypatch.setattr(fw, "compose_answer", mock_compose)
    monkeypatch.setattr(fw.agent, "related_proofs", lambda *_: [], raising=False)
    monkeypatch.setattr(fw.agent, "ask_agent", investigation)
    with fw.capture():
        rows = await fw.run_pair(args)
    assert calls == [["S1", "S2"], ["S1"], ["S1"]]
    assert rows["A"]["writerHash"] == rows["B"]["writerHash"]
    assert rows["B"]["extras"] == [] and rows["A"]["extras"] == sources[1:]
    assert rows["B"]["usage"]["input"] == 120
    assert rows["B"]["sharedUsage"]["input"] == 100
    assert rows["B"]["sources"] == sources[:1]
