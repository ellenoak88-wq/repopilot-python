import json
import httpx
from repopilot.completion import complete, group_symbols, load_index
from repopilot.server import create_app
from repopilot.store import Store


def test_no_evidence_is_displaced_by_budget_or_oversized_function():
    path='a.go'
    lines=[str(i) for i in range(1,181)]
    source={path:'\n'.join(lines)}
    spans=[(1,25),(31,55),(61,120)]
    groups=group_symbols([dict(path=path,start=a,end=b,name=f'f{a}') for a,b in spans])
    def hit(a,b):
        return dict(path=path,start=a,end=b,text='\n'.join(lines[a-1:b]),score=9)
    original=[hit(1,3),hit(31,34),hit(70,72),hit(121,121)]
    result,added=complete(original,source,groups)
    assert added==22 and result[1:]==original[1:]
    assert result[0]['score']==9 and result[0]['text']==source[path].split('\n25\n')[0]+'\n25'
    assert original[0]['end']==3
    assert complete(original,{path:'x'*9999+'\n'+source[path]},groups)[0][0]==original[0]


async def test_chat_returns_complete_citable_body_for_matching_snapshot(tmp_path, monkeypatch, offline_agent):
    monkeypatch.setenv('DATA_DIR',str(tmp_path))
    store=Store(':memory:')
    try:
        lines=['package demo','func Long() {']+['  println("findMarker")']*73+['}']
        text='\n'.join(lines)
        repo=store.save_repository(dict(id='demo/example',name='example',demo=True,sha='abc'),
                                   [dict(path='demo.go',content=text)])
        dest=tmp_path/'serena'/f"{repo['indexVersion']}.json"
        dest.parent.mkdir()
        dest.write_text(json.dumps(dict(schema=1,indexVersion=repo['indexVersion'],
                            symbols=[dict(path='demo.go',start=2,end=len(lines),name='Long')])))
        assert not load_index(tmp_path,'0'*64)
        app=create_app(store=store,agent=offline_agent)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://127.0.0.1:3211') as client:
            res=await client.post('/api/chat',json=dict(repo=repo['id'],question='findMarker',retrieval='bm25'))
        assert res.status_code==200,res.text
        answer=res.json()
        assert any(s['start']<=2 and s['end']==len(lines) and s['text']=='\n'.join(lines[s['start']-1:]) for s in answer['sources'])
        assert 'Serena' in answer['trace'][0]['detail']
    finally:
        store.close()
