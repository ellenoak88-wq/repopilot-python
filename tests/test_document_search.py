from contextlib import closing

import httpx
from repopilot.document_search import DocumentSourceSearch
from repopilot.hybrid import HybridRetrieval
from repopilot.locate import locate
from repopilot.server import create_app
from repopilot.store import Store
from test_hybrid import FakeEmbedder, META


async def test_default_answers_have_snapshot_lines_and_doc_fallback(tmp_path,offline_agent):
    files = [
        dict(path='README.md',content='# Installation\nLaunch with widget start'),
        dict(path='cache.py',content='\n'*60+'def load_cache():\n    if expired:\n        return stale\n'),
        dict(path='settings.toml',content='CACHE_TTL = 60'),
    ]
    with closing(Store(tmp_path/'test.db')) as store:
        repo = store.save_repository(META,files)
        emb = FakeEmbedder()
        app = create_app(store=store,embedder=emb,agent=offline_agent)
        async with httpx.AsyncClient(base_url='http://127.0.0.1:3211',transport=httpx.ASGITransport(app=app)) as client:
            async def chat(q):
                res = await client.post('/api/chat',json={'repo':repo['id'],'question':q})
                assert res.status_code == 200,res.text
                return res.json()
            first = await chat('怎么安装')
            assert first['sources'][0]['path']=='README.md' and '文档' in first['trace'][0]['detail']
            named = await chat('函数 load_cache() 在哪里定义？')
            assert named['sources'][0]['path']=='cache.py' and 'def load_cache()' in named['sources'][0]['text']
            code = await chat('缓存过期时走什么分支？')
            assert any(s['path']=='cache.py' and 'return stale' in s['text'] for s in code['sources'])
            cfg = await chat('配置键 CACHE_TTL')
            assert cfg['sources'][0]['path']=='settings.toml'
        engine = HybridRetrieval(store,emb,documents=True)
        built = await engine.build(repo)
        assert built['indexedChunks']==1
        assert HybridRetrieval(store,emb).status(repo)['state']=='missing'
        loc = DocumentSourceSearch(engine,repo,store.chunks(repo['id'],documents=True),files,{})
        semantic = await loc.retrieve('无字面线索')
        assert semantic['items'][0]['path']=='README.md' and not semantic['warning']
        assert emb.query_calls==1
        gap = await loc.retrieve('stale',kind='code',gap=True)
        assert len(gap['items'])==1 and gap['items'][0]['hitLine']==63
        assert not (await loc.retrieve('stale',kind='code',gap=True,shown=gap['items']))['items']
        assert not locate(files,{},'missing_literal')


def test_line_hit_expands_to_smallest_symbol_and_stays_on_hit():
    files=[dict(path='deep.go',content='\n'.join(['// x']*70 + ['return fallback'] + ['// x']*50))]
    hit, = locate(files,{'deep.go':[(50,100,'outer'),(68,75,'inner')]},'fallback')
    assert (hit['start'],hit['hitLine'],hit['end'])==(68,71,75)
    assert hit['text']== '\n'.join(files[0]['content'].split('\n')[67:75])
