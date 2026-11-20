from eval.agentic_search import build_list, plan_action, views
import pytest

def chunks(n):
    return [dict(path='p/x.go',start=i,end=i,text='x'*1000) for i in range(1,n+1)]

def test_new_observations_can_enter_without_duplicate_ids_or_external_paths():
    source=chunks(52)
    base=source[:50]
    ranked=build_list(base,[base[0],source[50]], [11,2])
    assert len(ranked)==50 and ranked[:2]==[source[50],base[1]] and len({r['start'] for r in ranked})==50
    assert plan_action({'action':'stop'},base)==('','')
    assert plan_action({'action':'search','query':'findFn','directory':'other'},base)==('findFn','')
    assert plan_action({'action':'search','query':'findFn','directory':'p'},base)==('findFn','p')
    assert len(views(base[:1])[0]['excerpt'])==900
    with pytest.raises(ValueError):
        build_list(base,[],[1,1])
