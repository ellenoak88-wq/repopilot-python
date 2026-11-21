from eval.wiki_pair import aggregate, apply_reviews
import pytest


def test_review_does_not_treat_missing_or_unanswerable_as_pass():
    rows = [
        dict(id="x", arm=a, blindId=a, answer="sample", covered=0, required=0, seconds=2, toolCalls=1)
        for a in ("paths", "facts")
    ]
    rows.append(dict(id="y", arm="paths", error="failed"))
    assert aggregate(rows)["judgedPairs"] == 0
    report: dict = dict(runs=rows)
    judged = apply_reviews(
        report,
        {a: dict(correct=a == "facts", supported=False, reason="checked") for a in ("paths", "facts")},
    )["summary"]
    assert isinstance(judged, dict)
    assert (
        judged["effects"]["correct"]["win"] == 1
        and judged["arms"]["paths"]["attempted"] == 2
        and judged["arms"]["paths"]["answerable"] == 0
    )
    with pytest.raises(ValueError):
        apply_reviews(dict(runs=rows), {"unknown": {}})
