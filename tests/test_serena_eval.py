from eval.compare_serena import interleave, line_budget


def span(i):
    return {'path':'file.go', 'start':i, 'end':i+3}


def test_overlap_does_not_spend_a_second_result_slot():
    base=[span(i) for i in (1,10,20,30,40)]
    symbols=[span(i) for i in (1,10,100,20)]
    assert interleave(base,symbols,5)==[span(i) for i in (1,10,100,20,30)]
    assert interleave(base,[],5)==base
    assert line_budget([span(1),span(10)],6)==[span(1),dict(span(10),end=11)]
