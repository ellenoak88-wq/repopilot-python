"""Transactional, one-time import of a legacy SQLite database into PostgreSQL."""
import argparse
from psycopg import sql
import os
from contextlib import closing
from pathlib import Path

from .database import Postgres, read_snapshot
from .store import Store
from .sections import SectionService
from .checklist import ChecklistService
from .discovery import DiscoveryService
from .hybrid import DOCUMENT_TYPES, HybridRetrieval, index_tables
from .document_index import DocumentIndexes


TABLES = ('repositories','files','sessions','chats','project_sections','repo_sections','repo_preferences',
          'upstream_checks','update_notes','update_dismissals','session_compactions',
          'checklists','checklist_attempts','operation_events','runtime_settings','discovery_cache','vector_indexes','vector_batches','routed_vector_indexes','routed_vector_batches',
          'document_permissions', *(table for kind in DOCUMENT_TYPES for table in index_tables(kind)))
ORDERED = {'repositories','sessions','project_sections'}
MARK = 'sqlite-import-v1'


def install_schema(store):
    SectionService(store)
    ChecklistService(store)
    DiscoveryService(store)
    HybridRetrieval(store, None)
    DocumentIndexes.ensure_schema(store.db)


def migrate(source):
    """Copy supported SQLite tables into empty PostgreSQL storage atomically. A completed migration returns None."""
    source = Path(source).resolve(strict=True)
    # Check before opening the obsolete file: normal restarts never scan the legacy store.
    with closing(Postgres()) as pg, pg:
        pg.execute('SELECT pg_advisory_xact_lock(1548339522)')
        pg.execute('CREATE TABLE IF NOT EXISTS storage_migrations (name TEXT PRIMARY KEY, completed_at TIMESTAMPTZ NOT NULL DEFAULT now())')
        if pg.execute('SELECT 1 FROM storage_migrations WHERE name=?', (MARK,)).fetchone():
            return None
        install_schema(Store(connection=pg, upgrade_existing=False))
        for table in TABLES:
            pg.execute(f'LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE')
            if pg.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
                raise ValueError('目标库已有业务数据，拒绝覆盖或合并。请改用空数据库。')
        with read_snapshot(source) as src:
            names = {n for n, in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if not {'repositories','files','chats'} <= names:
                raise ValueError('源文件不是支持的 RepoPilot 数据库。')
            quick = src.execute('PRAGMA quick_check').fetchone()
            if not quick or quick[0] != 'ok':
                raise ValueError('SQLite 完整性检查失败。')
            retired_tables = {'wiki_pages', 'wiki_entries', 'wiki_editions', 'wiki_focus'}
            unknown = names - set(TABLES) - retired_tables
            if unknown:
                raise ValueError('存在未识别的表，未迁移：' + ', '.join(sorted(unknown)))
            counts = {}
            for table in TABLES:
                if table not in names:
                    continue
                columns = [c[1] for c in src.execute(f'PRAGMA table_info({table})')]
                allowed = {c[0] for c in pg.execute('SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=?', (table,))}
                if not set(columns) <= allowed:
                    raise ValueError(f'{table} 包含不兼容的列。')
                if table in ORDERED:
                    columns.append('rowid')
                fields = ','.join('"'+c+'"' for c in columns)
                count = 0
                with pg.conn.cursor() as cur, cur.copy(sql.SQL('COPY {} ({}) FROM STDIN').format(sql.Identifier(table), sql.SQL(',').join(map(sql.Identifier,columns)))) as stream:
                    for row in src.execute(f'SELECT {fields} FROM {table}'):
                        stream.write_row(row)
                        count += 1
                total = pg.execute(f'SELECT count(*) FROM {table}').fetchone()
                if not total or count != total[0]:
                    raise ValueError(f'{table} 行数校验失败。')
                counts[table] = count
                if table in ORDERED or table in ('chats','operation_events'):
                    col = {'chats':'id','operation_events':'seq'}.get(table,'rowid')
                    pg.execute(f"SELECT setval(pg_get_serial_sequence('{table}','{col}'),coalesce(max({col}),1),count(*)>0) FROM {table}")
        pg.execute('INSERT INTO storage_migrations(name) VALUES (?)', (MARK,))
        return counts


def main():
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path(os.getenv('DATA_DIR','data'))/'repopilot.db')
    args = parser.parse_args()
    result = migrate(args.source)
    print('此前已完成迁移。' if result is None else f'已提交迁移并校验各表行数：{result}')


if __name__ == '__main__':
    main()
