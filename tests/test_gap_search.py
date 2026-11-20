from eval.gap_search import merge, eligible


def test_chosen_evidence_augments_protected_slots_without_overflow():
    cs=[dict(path='demo.go',start=i,end=i) for i in range(1,52)]
    base=cs[:50]
    assert merge(base,cs[49:],[],[])==base
    out=merge(base,cs[49:],[2,4],[2,1])
    assert out[:5]==[base[1],base[3],cs[50],cs[49],base[0]]
    assert len(out)==len({v['start'] for v in out})==50
    assert merge(base,cs[50:],[1,2,3,4,5],[1])==base


def test_test_filter_includes_go_and_ts_specs():
    assert eligible('internal/check_test.go','tests')
    assert eligible('web/actions.spec.ts','tests')
    assert not eligible('internal/check.go','tests')
