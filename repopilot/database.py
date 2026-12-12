"""PostgreSQL connection for the live app; SQLite is for offline fixtures and snapshots."""
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from collections.abc import Callable, Sequence
from typing import Any

import psycopg

from .workspace import active, schema_name


class Record(tuple):
    """Support named access, tuple unpacking and dict(row) across both drivers."""
    labels: dict

    def keys(self):
        return self.labels.keys()

    def __getitem__(self, key: Any) -> Any:
        return super().__getitem__(self.labels[key] if isinstance(key, str) else key)


def records(cursor) -> Callable[[Sequence[Any]], Record]:
    labels = {col.name: i for i, col in enumerate(cursor.description or ())}
    def make(values):
        row = Record(values)
        row.labels = labels
        return row
    return make


class Postgres:
    def __init__(self):
        self.owner = active.get()
        self.transactions = []
        self._conn = self.connect()
        self._closed = False

    def connect(self):
        if not os.getenv('DATABASE_URL') and not os.getenv('PGDATABASE'):
            raise ValueError('请配置 DATABASE_URL 或 PGDATABASE，不能自动选择数据库。')
        options: dict[str, Any] = {"options": "-csearch_path=" + schema_name(self.owner)} if self.owner else {}
        return psycopg.connect(os.getenv('DATABASE_URL') or '', autocommit=True, row_factory=records, **options,
                               connect_timeout=8, client_encoding='utf8', application_name='repopilot')

    @property
    def conn(self):
        # Reconnect on the next operation after an outage. Never retry an in-flight write.
        if self._conn.broken and not self.transactions and not self._closed:
            self._conn = self.connect()
        return self._conn

    def __enter__(self):
        tx = self.conn.transaction()
        tx.__enter__()
        self.transactions.append(tx)
        return self

    def __exit__(self, *exc):
        return self.transactions.pop().__exit__(*exc)

    def execute(self, query, args=()):
        # Application SQL uses qmark placeholders only for bound values.
        return self.conn.execute(query.replace('?', '%s'), args or None)

    def executemany(self, query, rows):
        cur = self.conn.cursor()
        cur.executemany(query.replace('?', '%s'), rows)
        return cur

    def executescript(self, ddl):
        return self.conn.execute(ddl)

    def iter_batches(self, query, args):
        with self.conn.cursor(name="vector_scan") as cur:
            cur.itersize = 8
            cur.execute(query.replace("?", "%s"), args)
            yield from cur

    def close(self):
        self._closed = True
        self._conn.close()


INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg.IntegrityError)


@contextmanager
def read_snapshot(filename=None):
    if filename is None:
        with closing(Postgres()) as pg, pg:
            pg.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            yield pg
    else:
        with closing(sqlite3.connect(Path(filename).resolve().as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            yield db
