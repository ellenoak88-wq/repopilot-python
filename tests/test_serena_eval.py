from eval.compare_serena import interleave, line_budget


def span(i):
    return {'path':'file.go', 'start':i, 'end':i+3}


def test_overlap_does_not_spend_a_second_result_slot():
    base=[span(i) for i in (1,10,20,30,40)]
    symbols=[span(i) for i in (1,10,100,20)]
    assert interleave(base,symbols,5)==[span(i) for i in (1,10,100,20,30)]
    assert interleave(base,[],5)==base
    assert line_budget([span(1),span(10)],6)==[span(1),dict(span(10),end=11)]

def test_serena_grep_equal_budget_compares_the_same_number_of_lines():
    from eval.serena_vs_grep import measure

    case = dict(id="example", evidence_groups=[dict(any_of=[dict(path="a.go", start=3, end=5)])])
    grep = [dict(path="a.go", start=3, end=3)]
    symbol = [dict(path="a.go", start=3, end=5)]
    rows = {}
    measure(rows, case, dict(grep=grep, symbol_bm25=symbol))
    result = rows["symbol_bm25"][0]
    assert result["hit_rate_at_5"] and result["startLineHit5"]
    assert result["lines5"] == 3 and not result["equalBudgetHit5"]
    assert rows["grep"][0]["startLineHit5"] and not rows["grep"][0]["hit_rate_at_5"]
