import httpx
import pytest

from repopilot.sections import SectionConflict, SectionService
from repopilot.server import create_app
from repopilot.store import Store


@pytest.fixture
def setup():
    store=Store(':memory:')
    for name in ('a','b','c','d'):
        store.save_repository(dict(id=f'acme/{name}',sha='first',demo=True),[dict(path='README.md',content='pytest testing')])
    yield store,SectionService(store)
    store.close()


def assign(sections,repo,section):
    return sections.assign(dict(repo=repo,sectionId=section,expectedSectionId=sections.membership(repo)))


def test_repo_move_and_sync_preserve_membership(setup):
    store,sections=setup
    one=sections.create('第一分区')['id']
    two=sections.create('第二分区')['id']
    assign(sections,'acme/a',one)
    assign(sections,'acme/a',two)
    store.save_repository(store.get('acme/a'),store.files('acme/a'))
    assert sections.membership('acme/a')==two


def test_section_validation_conflicts_and_deletion(setup):
    _,sections=setup
    one=sections.create('Python')
    with pytest.raises(SectionConflict):sections.create('python')
    with pytest.raises(ValueError):sections.create(' ')
    with pytest.raises(ValueError):sections.create('x'*61)
    assign(sections,'acme/a',one['id'])
    with pytest.raises(SectionConflict):sections.assign(dict(repo='acme/a',sectionId=None,expectedSectionId=None))
    with pytest.raises(SectionConflict):sections.delete(one)
    assign(sections,'acme/a',None)
    changed=sections.rename({**one,'name':'Backend'})
    assert changed['name']=='Backend'
    with pytest.raises(SectionConflict):sections.rename({**one,'name':'Old'})
    sections.delete(changed)
    assert sections.list()==[]


async def test_section_api_and_invalid_assignments(setup):
    store,_=setup
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store=store)),base_url='http://127.0.0.1:3211') as c:
        created=await c.post('/api/sections/create',json={'name':'学习'})
        assert created.status_code==201
        section=created.json()
        assert (await c.post('/api/sections/assign',json={'repo':'acme/a','sectionId':section['id'],'expectedSectionId':None})).status_code==200
        repo=(await c.get('/api/repo',params={'id':'acme/a'})).json()['repo']
        assert repo['sectionId']==section['id']
        assert (await c.get('/api/sections')).json()[0]['repoCount']==1
        assert (await c.post('/api/sections/delete',json=section)).status_code==409
        for value in [True,[],{},'missing']:
            assert (await c.post('/api/sections/assign',json={'repo':'acme/b','sectionId':value,'expectedSectionId':None})).status_code==400


def test_groups_persist_on_restart(tmp_path):
    path=tmp_path/'db'
    store=Store(path);store.save_repository(dict(id='a/b',sha='x'),[])
    sections=SectionService(store);section=sections.create('持久化')
    assign(sections,'a/b',section['id']);store.close()
    store=Store(path);sections=SectionService(store)
    assert sections.membership('a/b')==section['id']
    assert sections.list()[0]['repoCount']==1
    store.close()
