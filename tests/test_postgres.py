"""Real engine tests. Each case owns a new PostgreSQL schema, never the caller's tables."""
from contextlib import closing
import os
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from repopilot.store import Store
from repopilot.hybrid import HybridRetrieval
from repopilot.wiki import Wiki
from repopilot.sections import SectionService, SectionConflict
from repopilot.migrate_pg import migrate, install_schema
from repopilot.export_corpus import copy_postgres_corpus
from test_hybrid import FakeEmbedder, FILES, META


@pytest.fixture
def pg(monkeypatch):
    dsn = os.getenv('REPOPILOT_TEST_PG_DSN')
    if not dsn:
        pytest.skip('set REPOPILOT_TEST_PG_DSN to run PostgreSQL integration tests')
    schema = sql.Identifier('rgtest_'+uuid.uuid4().hex)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE SCHEMA {}').format(schema))
        monkeypatch.setenv('DATABASE_URL', make_conninfo(dsn, options='-csearch_path='+schema.as_string(admin)))
        try:
            yield
        finally:
            admin.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(schema))


async def test_import_and_use_live_data(pg, tmp_path):
    src = tmp_path/'legacy.db'
    rid = META['id']
    with closing(Store(src)) as old:
        install_schema(old)
        mixed = FILES + [dict(path="assets/config.json", content='{"version":2}'),
                         dict(path="Zulu/setup.py", content="value = 3")]
        repo = old.save_repository(META, mixed)
        sid = old.default_session(rid)['id']
        with old.db:
            old.db.execute("INSERT INTO upstream_checks VALUES (?,?,?,?,?,?)", (rid, repo['indexVersion'], 'head', 'tag', 'today', ''))
            old.db.execute("INSERT INTO update_notes VALUES (?,?,?,?,?,?,?)", (rid, 'base', 'head', 'summary', 5, 'claim', 1))
            old.db.execute("INSERT INTO update_dismissals VALUES (?,?,?)", (sid, 'base', 'head'))
        state = {'topic':'启动'}
        first = old.add_chat(rid, dict(question='怎么启动？', answer='运行 python。', continuationState=state), sid)
        wiki = Wiki(old)
        page = wiki.save(repo, {**wiki.draft(repo, first['id']), 'title':'启动'}, merge=False)
        await HybridRetrieval(old, FakeEmbedder()).build(repo)
    counts = migrate(src)
    assert counts and counts['routed_vector_batches'] and counts['wiki_entries'] == 1
    assert migrate(src) is None
    with closing(Store()) as live:
        assert live.get(rid) == repo
        assert live._one("SELECT remote_sha FROM upstream_checks WHERE repo=?", (rid,)) == {'remote_sha': 'head'}
        assert live._one("SELECT ahead FROM update_notes WHERE repo=?", (rid,)) == {'ahead': 5}
        assert live._one("SELECT head FROM update_dismissals WHERE session_id=?", (sid,)) == {'head': 'head'}
        assert [f["path"] for f in live.files(rid)] == sorted(f["path"] for f in mixed)
        assert live.default_session(rid)['id'] == sid
        assert live.sessions(rid)[0]['messageCount'] == 1
        assert live.context_history(rid,sid,repo['indexVersion'],4)[0]['continuationState'] == state
        assert Wiki(live).detail(repo,page['id'])['entries'][0]['answer'] == '运行 python。'
        assert live.history(rid,sid)[0]['id'] == first['id']
        assert live.add_chat(rid,{'question':'next'},sid)['id'] > first['id']
        sections = SectionService(live)
        sections.create('示例')
        with pytest.raises(SectionConflict):
            sections.create('示例')
        assert sections.list()[0]['repoCount'] == 0
        h = HybridRetrieval(live,FakeEmbedder())
        assert h.status(repo)['state'] == 'ready'
        result = await h.retrieve(repo,live.chunks(rid),'怎么启动')
        assert result['actual'] == 'hybrid' and result['items'][0]['path'] == 'README.md'
        with closing(Store(':memory:')) as offline:
            HybridRetrieval(offline,FakeEmbedder())
            copy_postgres_corpus(offline.db,rid)
            assert offline.files(rid) == live.files(rid)
            assert offline._one('SELECT count(*) AS n FROM chats') == {'n': 0}
            assert offline._one('SELECT vectors FROM routed_vector_batches') == live._one('SELECT vectors FROM routed_vector_batches')


def test_refuses_populated_target(pg,tmp_path):
    src = tmp_path/'legacy.db'
    with closing(Store(src)) as old:
        old.save_repository(META,FILES)
    with closing(Store()) as live:
        live.save_repository(dict(META,id='keep'),FILES)
        with pytest.raises(ValueError,match='目标库已有'):
            migrate(src)
        assert [r['id'] for r in live.list()] == ['keep']


def test_import_error_rolls_back(pg,tmp_path):
    src = tmp_path/'legacy.db'
    with closing(Store(src)) as old:
        old.save_repository(META,FILES)
        with old.db:
            old.db.execute('UPDATE files SET content=?',('unsupported\x00text',))
    with pytest.raises((ValueError, psycopg.Error)):
        migrate(src)
    with closing(Store()) as live:
        assert live.list() == []
    with closing(Store(src)) as old, old.db:
        old.db.execute('UPDATE files SET content=?',('fixed',))
    result = migrate(src)
    assert result and result['files'] == 2
