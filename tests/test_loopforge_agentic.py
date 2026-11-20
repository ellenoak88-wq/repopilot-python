from eval.loopforge_agentic import paired_metrics
from eval.run_loopforge import score


def test_partial_evidence_and_alternative_files():
    def group(*paths):
        return {'any_of':[dict(path=p,start=1,end=1) for p in paths]}
    # First case requires two files; the second can use a common alternative.
    cases=[dict(id='a', category='example', evidence_groups=[group('x'),group('y')]),
           dict(id='b', category='example', evidence_groups=[group('x','z'),group('z')])]
    rows=[score(c,[dict(path='x',start=1,end=1)]) for c in cases]
    stats=paired_metrics(cases,rows)
    assert stats['metrics']['5']['hitQuestions']==2
    assert stats['metrics']['5']['allGroupsQuestions']==0
    assert stats['metrics']['5']['unionRecallMacro']==0.5
    assert stats['byCategory']['crossFileRequired']['questions']==1
