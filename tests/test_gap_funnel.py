from eval.gap_funnel import stages, summarize


def chunk(name, start, end):
    return {"path": name, "start": start, "end": end}


def test_partial_evidence_needs_retained_partner_and_explicit_selection():
    a, b, c = chunk("x", 1, 2), chunk("x", 3, 5), chunk("y", 1, 1)
    groups = [{"any_of": [chunk("x", 1, 5)]}, {"any_of": [c]}]
    row = stages(groups, [a], [a, b, c], [2], [b, c])
    assert row["availableFromEight"] == row["eightAlone"] == [1, 2]
    assert row["modelSelected"] == [1]
    assert row["selectedIntoFive"] == []
    assert row["finalNew"] == [2]
    recovered = stages(groups, [a], [b], [1], [a, b])
    assert recovered["eightAlone"] == []
    assert recovered["selectedIntoFive"] == [1]


def test_existing_and_duplicate_sources_are_not_new_groups():
    a, b = chunk("a", 1, 1), chunk("b", 1, 1)
    groups = [{"any_of": [a, b]}]
    row = stages(groups, [a], [b], [1], [b])
    assert row["availableFromEight"] == row["selectedIntoFive"] == []
    assert summarize([row])["availableFromEight"] == {"questions": 0, "groups": 0}
