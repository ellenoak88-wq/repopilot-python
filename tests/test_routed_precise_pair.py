from eval.routed_precise_pair import targets
from eval.routed_precise_summary import summarize
import pytest
from typing import Any


def test_only_real_anchors_activate_line_read():
    a={'path':'src/cache.go','content':'return ErrCache'}
    b={'path':'other/net.go','content':'connection refused'}
    f=[a,b];s={'src/cache.go':[(1,1,'getCache')]}
    assert targets('cache fallback retry',f,s)==('',[])
    assert targets('read src/cache.go',f,s)==('path',[a])
    assert targets('find getCache calls',f,s)==('symbol',[a])
    assert targets('connection refused',f,s)==('error',[b])


def test_metric_retains_identity_on_equal_counts_and_checks_usage():
    def row(mode,group):
        return dict(id='x',mode=mode,required=2,groups={'initialTop5':[],'afterSearch':[group],
            'afterAllReads':[group],'finalCited':[group]},usage={'reportedRounds':1,'input':10,'output':2},
            rounds=1,tools=0,events=[])
    data: dict[str, Any]=dict(protocol={'cases':['x']},errors=[],answerRuns=[row('routed',0),row('routed_precise',1)])
    s=summarize(data)
    assert s['winners']=={'tie':1} and s['questionPairs'][0]['lost']==[0] and s['questionPairs'][0]['gained']==[1]
    data['answerRuns'][1]['usage']['reportedRounds']=0
    with pytest.raises(ValueError,match='usage'): summarize(data)
