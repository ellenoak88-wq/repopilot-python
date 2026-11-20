from eval.fixed_rerank import ranking
from repopilot.hybrid import chunk_key


def test_ce_and_blend_preserve_pool_and_break_ties_by_input_rank():
    items = [dict(path='x.go',start=i,end=i) for i in range(3)]
    rev = [2,1,0]
    ce = ranking('ce','',items,rev)
    blend = ranking('blend','',items,rev)
    assert ce == items[::-1]
    assert sorted(map(chunk_key,blend)) == list(map(chunk_key,items))
    assert blend.index(items[0]) < blend.index(items[2])
