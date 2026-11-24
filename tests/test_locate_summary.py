import pytest

from eval.locate_summary import summarize


def fixture():
    def row(mode,initial,visible,final):
        return dict(id='Q',mode=mode,required=2,category='code',usage=dict(input=12,output=4,reportedRounds=1),
            groups=dict(initialTop5=initial,afterSearch=visible,afterAllReads=visible,finalCited=final),
            rounds=1,tools=0,trace=[],seconds=2)
    return dict(protocol={'cases':['Q']},errors=[],answerRuns=[
        row('routed',[0],[0],[0]),row('locate',[],[0,1],[1]),row('agent_only',[],[0],[0])])


def test_different_gold_is_not_recovery_of_lost_gold():
    s=summarize(fixture())
    assert s['paired']['oldOnlyInitial']==s['paired']['oldOnlyInitialVisibleAgain']==1
    assert s['paired']['oldOnlyInitialCitedAgain']==0 and s['paired']['ties']==1
    assert s['aggregate']['locate']['addedCited']==1 and s['aggregate']['locate']['tokens']==16


def test_incomplete_arms_or_token_usage_must_not_be_silently_counted():
    report=fixture()
    report['answerRuns'][0]['usage']['reportedRounds']=0
    with pytest.raises(ValueError,match='usage'):
        summarize(report)
    report['answerRuns'].pop()
    with pytest.raises(ValueError,match='every question'):
        summarize(report)
