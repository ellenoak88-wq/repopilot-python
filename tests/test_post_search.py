import hashlib
import pytest

from eval.post_search import aggregate, stages


def source(i, line, text):
    return {"id": f"S{i}", "path": "file", "start": line, "end": line, "text": text}


def group(start, end, text):
    return {"any_of": [dict(path="file", start=start, end=end, sha256=hashlib.sha256(text.encode()).hexdigest())]}


def test_scores_search_read_and_citation_without_double_counting_repeated_sources():
    sources = [source(1, 1, "a"), source(2, 2, "b"), source(3, 3, "c")]
    groups = [group(1, 2, "a\nb"), group(3, 3, "c")]
    trace = [dict(label="检索仓库", sourceIds=["S1"]), dict(label="补充检索", sourceIds=["S2", "S1"]),
             dict(label="阅读文件", sourceIds=["S3"])]
    row = stages(dict(sources=sources, trace=trace, answer="正文 [S3]，示例 `[S1]`\n```txt\n[S2]\n```"), groups)
    assert row["afterSearch"] == ({0}, set()) and row["afterAllReads"] == ({0, 1}, {1})
    assert row["finalCited"] == ({1}, {1})
    no_tools = stages(dict(sources=[source(1, 3, "")], trace=trace[:1], answer="[S1]"), groups)
    summary = aggregate([(2, row, True), (2, no_tools, False)])
    assert summary["afterSearch"]["union"]["value"] == .25
    assert summary["afterSearch"]["hitQuestions"]["value"] == .5
    assert summary["afterAllReads"]["completeQuestions"]["value"] == .5
    assert summary["searchesWithNewGold"]["value"] == 1 and summary["newlyHitQuestions"] == 1
    assert summary["finalCited"]["singleChunk"]["value"] == .25
    with pytest.raises(ValueError, match="Unattributed"):
        stages(dict(sources=sources, trace=trace[:1], answer=""), groups)
