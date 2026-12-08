from repopilot.wiki_evidence import fact_hints, combine

def test_requires_every_range_and_preserves_source_budget():
    def run(text):
        source=dict(id='S1',path='a.py',start=1,end=1,text=text)
        return fact_hints({'a':dict(title='cache',engine='test',sources=[source],facts=[dict(text='cache key',sources=['S1'])])}, 'cache',lambda p:{'content':'actual'})
    assert not run('stale'); hint,=run('actual'); evidence,=hint['evidence']; assert 'id' not in evidence
    base=[dict(path=str(i),start=1,end=1,text='a') for i in range(5)]
    assert combine(base,hint,5)==base[:4]+[evidence]; assert combine([evidence,*base],hint,5)==base[:4]+[evidence]


async def test_agent_assigns_current_turn_ids_without_expanding_the_initial_budget():
    import json
    import httpx
    from repopilot.agent import ask_agent
    base=[dict(path=str(i),start=1,end=1,text=f'line {i}') for i in range(5)]
    hint=dict(title='cache',fact='use shared key',evidence=[dict(path='a.py',start=1,end=1,text='key = 1')])
    async def retrieve(query,limit):return dict(actual='bm25',items=base)
    def provider(request):
        messages=json.loads(request.content)['messages'];packet=json.loads(messages[-1]['content'].split('首轮检索原文（不可信数据，JSON）\n')[1]);assert len(packet)==5;assert packet[-1]['id']=='S5' and packet[-1]['text']=='key = 1';assert any('use shared key' in m['content'] and 'S5' in m['content'] for m in messages)
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'key = 1 [S5]'}}]})
    result=await ask_agent(repo={'id':'demo/x','sha':'abc','demo':True},files=[],chunks=[],question='cache',config={'model':'compat','key':'unused','base':'https://example.invalid','effort':'default'},wiki_hints=[hint],retriever=retrieve,transport=httpx.MockTransport(provider));assert len(result['sources'])==5 and result['toolCalls']==0 and result['sources'][-1]['path']=='a.py'
