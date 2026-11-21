from repopilot.wiki_evidence import fact_hints, combine

def test_requires_every_range_and_preserves_source_budget():
    def run(text):
        source=dict(id='S1',path='a.py',start=1,end=1,text=text)
        return fact_hints({'a':dict(title='cache',engine='test',sources=[source],facts=[dict(text='cache key',sources=['S1'])])}, 'cache',lambda p:{'content':'actual'})
    assert not run('stale'); hint,=run('actual'); evidence,=hint['evidence']; assert 'id' not in evidence
    base=[dict(path=str(i),start=1,end=1,text='a') for i in range(5)]
    assert combine(base,hint,5)==base[:4]+[evidence]; assert combine([evidence,*base],hint,5)==base[:4]+[evidence]
