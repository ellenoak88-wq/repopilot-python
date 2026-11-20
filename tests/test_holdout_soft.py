import json

from eval.holdout_soft import aggregate, deltas
from eval.run_loopforge import score


def sample_result(identifier, ranks):
    groups = [{"any_of": [{"path": name, "start": 1, "end": 1}]} for name in ("a", "b")]
    items = [dict(path=name, start=1, end=1) for name in ranks]
    return score({"id": identifier, "evidence_groups": groups}, items)


def test_group_recall_and_complete_questions_are_distinct():
    hard = [sample_result("private-A", ["a"]), sample_result("private-B", ["a", "b"])]
    soft = [sample_result("private-A", ["a", "b"]), sample_result("private-B", ["a"])]
    result = aggregate(hard)
    assert result["5"]["hitQuestions"] == 2
    assert result["5"]["allGroupsQuestions"] == 1
    assert "private-" not in json.dumps(result)
    assert deltas(hard, soft, 5) == dict(
        questionsGained=1, questionsLost=1, groupsGained=1, groupsLost=1
    )


def test_evidence_moving_into_top_five_can_leave_top_fifty_unchanged():
    hard = [sample_result("private", ["a", "c", "d", "e", "f", "b"])]
    soft = [sample_result("private", ["a", "b"])]
    assert deltas(hard, soft, 5)["questionsGained"] == 1
    assert not any(deltas(hard, soft, 50).values())
