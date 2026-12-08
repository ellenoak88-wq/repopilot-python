import hashlib

from eval.post_search import investigation_metrics


def source(i, line, text):
    return {"id": f"S{i}", "path": "file", "start": line, "end": line, "text": text}


def group(start, end, text):
    return {"any_of": [dict(path="file", start=start, end=end, sha256=hashlib.sha256(text.encode()).hexdigest())]}


def test_scores_search_read_and_citation_without_double_counting_repeated_sources():
    sources = [source(1, 1, "a"), source(2, 2, "b"), source(3, 3, "c")]
    groups = [group(1, 2, "a\nb"), group(3, 3, "c")]
    result = {"sources": sources, "evidenceSnapshot": {"citedIds": ["S3"]}}
    count, scores = investigation_metrics(result, groups)
    assert count == 2 and scores["allOpened"] == scores["first5Opened"] == {
        "union": 2, "singleChunk": 1, "hitQuestions": 1, "completeQuestions": 1}
    assert scores["finalCited"]["union"] == 1 and scores["finalCited"]["completeQuestions"] == 0
