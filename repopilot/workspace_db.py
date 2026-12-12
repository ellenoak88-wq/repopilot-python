"""Bound the single web event loop's synchronous connections across private workspaces."""
import os
from contextlib import contextmanager

from psycopg import sql
from psycopg.pq import TransactionStatus

from .database import Postgres
from .workspace import active, schema_name


class WorkspacePool:
    """Lease connections only for synchronous statements or transactions, never across awaits.

    Used by the web loop only. Worker threads and streaming snapshot readers own separate connections.
    """
    def __init__(self, registry):
        self.limit = int(os.getenv("REPOPILOT_WEB_POOL_SIZE", "8"))
        if not 1 <= self.limit <= 64:
            raise ValueError("REPOPILOT_WEB_POOL_SIZE 必须在 1 到 64 之间。")
        self.idle = []
        self.size = 0
        name = registry.execute("SELECT current_schema()").fetchone()[0]
        self.registry = sql.Identifier(name).as_string(registry.conn)
        self.slots = f"{self.registry}.repopilot_chat_slots"
        registry.execute(f"""CREATE TABLE IF NOT EXISTS {self.slots}(
            workspace TEXT NOT NULL, run_id TEXT NOT NULL, PRIMARY KEY(workspace, run_id))""")
        # The same trigger also runs for Celery's dedicated connections and cascaded deletes.
        registry.execute(f"""CREATE OR REPLACE FUNCTION {self.registry}.repopilot_sync_slot()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP='DELETE' THEN
                    DELETE FROM {self.slots} WHERE workspace=TG_TABLE_SCHEMA AND run_id=OLD.id;
                ELSIF NEW.state IN ('queued','running','pausing') THEN
                    INSERT INTO {self.slots} VALUES(TG_TABLE_SCHEMA, NEW.id) ON CONFLICT DO NOTHING;
                ELSE
                    DELETE FROM {self.slots} WHERE workspace=TG_TABLE_SCHEMA AND run_id=NEW.id;
                END IF;
                RETURN NULL;
            END $$""")

    def register(self, db, owner):
        """Install the slot mirror and reconcile pre-upgrade jobs under a short write lock."""
        schema = schema_name(owner)
        with db:
            db.execute(f"LOCK TABLE {schema}.chat_runs IN SHARE ROW EXCLUSIVE MODE")
            db.execute(f"""CREATE OR REPLACE TRIGGER repopilot_chat_slot
                AFTER INSERT OR UPDATE OF state OR DELETE ON {schema}.chat_runs
                FOR EACH ROW EXECUTE FUNCTION {self.registry}.repopilot_sync_slot()""")
            db.execute(f"DELETE FROM {self.slots} WHERE workspace=?", (schema,))
            db.execute(f"""INSERT INTO {self.slots} SELECT ?,id FROM {schema}.chat_runs
                        WHERE state IN ('queued','running','pausing')""", (schema,))

    def acquire(self, db):
        """Switch search path before exposing any leased connection to another account."""
        while self.idle:
            previous, conn = self.idle.pop()
            if conn.closed:
                self.size -= 1
                continue
            if previous != db.owner:
                try:
                    conn.execute("SET search_path TO " + schema_name(db.owner))
                except BaseException:
                    conn.close()
                    self.size -= 1
                    raise
            return conn
        if self.size >= self.limit:
            raise RuntimeError("Web 数据库连接池已满。")
        conn = db.connect()
        conn.prepare_threshold = None
        self.size += 1
        return conn

    def release(self, db, conn):
        """Discard interrupted connections instead of returning an open transaction to the pool."""
        if conn.closed or conn.info.transaction_status != TransactionStatus.IDLE:
            conn.close()
            self.size -= 1
        else:
            self.idle.append((db.owner, conn))

    def close(self):
        """Close idle web connections after all workspace lifespans have exited."""
        while self.idle:
            self.idle.pop()[1].close()
            self.size -= 1


class WorkspaceDB(Postgres):
    """Pin one lease through nested transactions. Ordinary psycopg cursors buffer all result rows."""
    def __init__(self, pool):
        self.owner = active.get()
        if not self.owner:
            raise ValueError("缺少工作区。")
        self.pool = pool
        self.transactions = []
        self._closed = False
        self._conn = None

    @property
    def conn(self):
        if self._conn is None:
            raise RuntimeError("工作区连接必须在事务内使用。")
        return self._conn

    def __enter__(self):
        if self._closed:
            raise RuntimeError("工作区已关闭。")
        if not self.transactions:
            self._conn = self.pool.acquire(self)
        try:
            return super().__enter__()
        except BaseException:
            self._release()
            raise

    def _release(self):
        if not self.transactions and self._conn is not None:
            self.pool.release(self, self._conn)
            self._conn = None

    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self._release()

    @contextmanager
    def _statement(self):
        if self._closed:
            raise RuntimeError("工作区已关闭。")
        if self.transactions:
            yield self.conn
        else:
            conn = self.pool.acquire(self)
            try:
                yield conn
            finally:
                self.pool.release(self, conn)

    def execute(self, query, args=()):
        """Execute one buffered statement on the current lease or borrow a short-lived one."""
        with self._statement() as conn:
            return conn.execute(query.replace("?", "%s"), args or None)

    def executemany(self, query, rows):
        """Keep an entire batch on one lease."""
        with self._statement() as conn:
            cur = conn.cursor()
            cur.executemany(query.replace("?", "%s"), rows)
            return cur

    def executescript(self, ddl):
        """Initialize this account's schema using the current search path."""
        with self._statement() as conn:
            return conn.execute(ddl)

    def close(self):
        """Invalidate this workspace handle without closing the shared pool."""
        self._closed = True
        self._release()
