import hashlib

from eval.chat_metrics import covered_groups, score_turn, summarize


def ref(path, start, text):
    return dict(path=path, start=start, end=start + text.count("\n"), sha256=hashlib.sha256(text.encode()).hexdigest())


def test_visible_evidence_and_conditional_denominators():
    groups = [dict(any_of=[ref("a", 1, "call")]), dict(any_of=[ref("old", 1, "body"), ref("a", 2, "def\nbody")])]
    sources = [dict(id="S1", path="a", start=1, end=3, text="call\ndef\nbo"),
               dict(id="S2", path="a", start=3, end=3, text="body")]
    assert covered_groups(groups, sources[:1]) == {0}
    assert covered_groups(groups, sources[1:]) == set()
    row = dict(initialIds=["S1"], sources=sources, answer="checked [S1][S2][S2][S99]",
               actions=[dict(label="查看目录"), dict(label="阅读文件")])
    r = score_turn(row, groups)
    assert (r["gained"], r["newlyCited"], r["evidenceCalls"], r["searchCalls"]) == (1, 1, 1, 0)
    sufficient = score_turn({**row, "actions": []}, groups[:1])
    missed = score_turn({**row, "sources": sources[:1], "actions": []}, groups)
    uncited = score_turn({**row, "answer": "checked [S1]"}, groups)
    summary = summarize([r, sufficient, missed, uncited])
    assert summary["evidenceFetchWhenMissing"]["value"] == 2/3
    assert summary["evidenceFetchWhenSufficient"]["value"] == 0
    assert summary["missingGroupsRecovered"]["value"] == 2/3
    assert summary["recoveredGroupsCited"]["value"] == 1/2
    assert summary["citedGoldCoverage"]["value"] == 5/7
    assert summarize([sufficient])["recoveredGroupsCited"]["value"] is None
