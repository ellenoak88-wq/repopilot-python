"""Durable lifecycle, event replay and fenced writes for background chat."""
import json
import os
import time
from datetime import datetime

from . import operations
from .trajectory import DDL, Trajectory
from .execution_view import USAGE_KEYS
from .model_resilience import ModelCircuits
from .graph_execution import DDL as GRAPH_DDL

ACTIVE = ("queued", "running", "pausing", "paused")
ACTIVE_SQL = "('queued','running','pausing','paused')"
LEASE_SECONDS = 20
DISPATCH_SECONDS = 5
DELIVERY_SECONDS = 60


class RunConflict(ValueError):
    """The requested transition conflicts with the stored session or run."""


class RunCapacity(Exception):
    """The single API instance has admitted its configured number of chat requests."""


class RunUnavailable(Exception):
    """An execution which paused, stopped, or lost its lease."""


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ChatRuns:
    """Persist detached chat ownership, checkpoints and ordered events in the application database."""
    def __init__(self, store, *, initialize=True):
        self.store, self.db = store, store.db
        self.limit = int(os.getenv("CHAT_MAX_CONCURRENT", "20"))
        if not 1 <= self.limit <= 20:
            raise ValueError("CHAT_MAX_CONCURRENT must be between 1 and 20")
        self.trajectory = Trajectory(self.db)
        self.lock = " FOR UPDATE" if store.postgres else ""
        if not initialize:
            return
        with self.db:
            if store.postgres:
                self.db.execute("SELECT pg_advisory_xact_lock(629827143)")
            ModelCircuits(store).install()
            self.db.executescript(f"""
                CREATE TABLE IF NOT EXISTS chat_runs (
                    id TEXT PRIMARY KEY, repo TEXT NOT NULL,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    request TEXT NOT NULL, state TEXT NOT NULL, epoch BIGINT NOT NULL DEFAULT 0,
                    lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
                    dispatch_after DOUBLE PRECISION NOT NULL DEFAULT 0,
                    updated_at DOUBLE PRECISION NOT NULL, seq BIGINT NOT NULL DEFAULT 0
                );
                {DDL}
                {GRAPH_DDL}
                CREATE UNIQUE INDEX IF NOT EXISTS chat_runs_active_session
                    ON chat_runs(session_id) WHERE state IN {ACTIVE_SQL};
                CREATE INDEX IF NOT EXISTS chat_runs_dispatch ON chat_runs(state,dispatch_after);
                CREATE TABLE IF NOT EXISTS chat_tool_details (
                    run_id TEXT NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
                    round_no INTEGER NOT NULL, call_id TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(run_id,round_no,call_id)
                );
                CREATE TABLE IF NOT EXISTS chat_run_usage (
                    run_id TEXT PRIMARY KEY REFERENCES chat_runs(id) ON DELETE CASCADE, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_run_steps (
                    run_id TEXT NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL, name TEXT NOT NULL, result TEXT NOT NULL,
                    PRIMARY KEY(run_id,position)
                );
                CREATE TABLE IF NOT EXISTS chat_run_events (
                    run_id TEXT NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
                    seq BIGINT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(run_id,seq)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS chats_run_id ON chats({store.field('payload', 'runId')})
                    WHERE {store.field('payload', 'runId')} IS NOT NULL;
            """)

    def clock(self):
        if self.store.postgres:
            return float(self.db.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp())").fetchone()[0])
        return time.time()

    def row(self, run_id, *, locked=False):
        return self.store._one("SELECT * FROM chat_runs WHERE id=?" + (self.lock if locked else ""), (run_id,))

    @staticmethod
    def view(row):
        request = json.loads(row["request"])
        return {"id": row["id"], "repo": row["repo"], "sessionId": row["session_id"], "state": row["state"],
                **{key: request[key] for key in ("question", "repoSha", "indexVersion", "model", "effort")}}

    def active(self, repo, session=None, *, ignore_case=False):
        """Find an unfinished run; GitHub import requests may use different repository casing."""
        predicate = "lower(repo)=lower(?)" if ignore_case else "repo=?"
        sql = f"SELECT * FROM chat_runs WHERE {predicate} AND state IN {ACTIVE_SQL}"
        return self.store._one(sql + (" AND session_id=?" if session else ""),
                               (repo, session) if session else (repo,))

    def admitted_count(self):
        """Return the number of durable runs holding a chat slot in this workspace."""
        return self.db.execute("SELECT count(*) FROM chat_runs WHERE state IN ('queued','running','pausing')").fetchone()[0]

    def require_capacity(self, foreground=0):
        """Count admitted queued/running/pausing jobs plus foreground streams; paused jobs keep only their session."""
        pool = getattr(self.db, "pool", None)
        count = (self.db.execute(f"SELECT count(*) FROM {pool.slots}").fetchone()[0]
                 if pool else self.admitted_count())
        if count + foreground >= self.limit:
            raise RunCapacity(f"问答已达到 {self.limit} 路并发上限，请稍后重试。")

    def _admission_lock(self):
        """Serialize durable starts and resumes across PostgreSQL connections inside their transaction."""
        if self.store.postgres:
            self.db.execute("SELECT pg_advisory_xact_lock(629827144)")

    def start(self, run_id, repo, session, request, *, foreground=0):
        """Admit a detached request atomically. An identical retry keeps its ID even at capacity."""
        with self.db:
            self._admission_lock()
            if not self.db.execute("SELECT id FROM sessions WHERE id=? AND repo=?" + self.lock, (session, repo)).fetchone():
                raise RunConflict("会话已删除。")
            if row := self.row(run_id):
                old = json.loads(row["request"])
                keys = ("question", "model", "effort", "mode")
                if (row["repo"], row["session_id"]) != (repo, session) or any(old[k] != request[k] for k in keys):
                    raise RunConflict("问答任务编号已被其他请求使用。")
                return self.view(row)
            if self.active(repo, session):
                raise RunConflict("此会话已有问答任务，请继续或停止该任务。")
            self.require_capacity(foreground)
            request = {**request, "requestId": operations.request_id.get(), "submittedAt": self.clock()}
            self.db.execute("INSERT INTO chat_runs(id,repo,session_id,request,state,updated_at) VALUES (?,?,?,?,'queued',?)",
                            (run_id, repo, session, dumps(request), self.clock()))
            operations.event("chat.queued", db=self.db, identifier=run_id, model=request.get("model"))
            return self.view(self.row(run_id))

    def _append(self, row, events):
        if not events:
            return
        visible = []
        for event in events:
            if event["type"] == "tool-detail":
                self.db.execute("""INSERT INTO chat_tool_details VALUES (?,?,?,?)
                    ON CONFLICT(run_id,round_no,call_id) DO UPDATE SET payload=excluded.payload""",
                    (row["id"], event["round"], event["callId"], dumps(event["payload"])))
            else:
                visible.append(event)
                if event["type"] == "usage":
                    self.db.execute("""INSERT INTO chat_run_usage VALUES (?,?)
                        ON CONFLICT(run_id) DO UPDATE SET payload=excluded.payload""", (row["id"], dumps(event)))
        events = visible
        seq = row["seq"]
        self.db.executemany("INSERT INTO chat_run_events VALUES (?,?,?)",
                            [(row["id"], seq + i, dumps(event)) for i, event in enumerate(events, 1)])
        self.db.execute("UPDATE chat_runs SET seq=?, updated_at=? WHERE id=?",
                        (seq + len(events), self.clock(), row["id"]))

    def observe(self, run_id, epoch, event, parts):
        """Commit a display snapshot and its small SSE notification under the same owner lock."""
        with self.db:
            row = self._owned(run_id, epoch)
            entry = self.trajectory.write(run_id, row["seq"] + 1, self.clock(), event, parts)
            if entry:
                self._append(row, [{"type": "trajectory", "step": entry}])

    def unfinished_history(self, repo, session):
        """List recent stopped and failed investigations with saved steps; they have no answer row."""
        rows = self.db.execute(f"""SELECT id,state,updated_at,{self.store.field("r.request","question")} FROM chat_runs r
            WHERE repo=? AND session_id=? AND state IN ('cancelled','failed')
            AND EXISTS (SELECT 1 FROM trajectory_steps t WHERE t.run_id=r.id)
            ORDER BY updated_at DESC LIMIT 20""", (repo, session)).fetchall()
        return [{"runId": rid, "state": state, "time": stamp, "question": question}
                for rid, state, stamp, question in rows]

    def tool_detail(self, run_id, round_no, call_id):
        """Read one recorded tool result after the caller has verified the run's session."""
        row = self.db.execute("SELECT payload FROM chat_tool_details WHERE run_id=? AND round_no=? AND call_id=?",
                              (run_id, round_no, call_id)).fetchone()
        return json.loads(row[0]) if row else None

    def session_usage(self, repo, session, exclude=""):
        """Return cumulative reported usage and the latest turn outside the optionally excluded live run."""
        rows = self.db.execute("""SELECT u.payload,r.updated_at FROM chat_run_usage u JOIN chat_runs r ON r.id=u.run_id
            WHERE r.repo=? AND r.session_id=? AND r.id<>? ORDER BY r.updated_at,r.id""",
            (repo, session, exclude)).fetchall()
        latest = None
        snapshot_time = None
        totals = dict.fromkeys(USAGE_KEYS, 0)
        missing = 0
        def add(usage):
            for key in USAGE_KEYS:
                totals[key] += usage.get(key, 0)
        for payload, snapshot_time in rows:
            event = json.loads(payload)
            add(event["usage"])
            latest = {"usage": event["usage"], "contextUsage": event.get("contextUsage")}
        run = self.store.field("c.payload", "runId")
        old = self.db.execute(f"""SELECT {self.store.field("c.payload", "usage")},
            {self.store.field("c.payload", "contextUsage")}, {self.store.field("c.payload", "createdAt")} FROM chats c
            WHERE c.repo=? AND c.session_id=? AND COALESCE({run},'')<>?
            AND NOT EXISTS (SELECT 1 FROM chat_run_usage u WHERE u.run_id={run}) ORDER BY c.id""",
            (repo, session, exclude or "!")).fetchall()
        for raw, _, _ in old:
            usage = json.loads(raw) if raw else {}
            if usage.get("reportedRounds"):
                add(usage)
            else:
                missing += 1
        if old:
            raw, context, created = old[-1]
            try:
                saved_at = datetime.fromisoformat(created).timestamp() if created else 0
            except (ValueError, TypeError, OverflowError):
                saved_at = 0
            if snapshot_time is None or saved_at > snapshot_time:
                latest = {"usage": json.loads(raw) if raw else None,
                          "contextUsage": json.loads(context) if context else None}
        return dict(usage=totals, lastTurn=latest, contextUsage=latest["contextUsage"] if latest else None,
                    missingTurns=missing, legacyTurns=len(old))

    def _transition(self, row, state, *, lease: float=0):
        self.db.execute("UPDATE chat_runs SET state=?,lease_until=?,dispatch_after=?,updated_at=? WHERE id=?",
                        (state, lease, 0, self.clock(), row["id"]))
        changes = self.trajectory.interrupt(row["id"], state, self.clock(), "") if state in {"paused", "cancelled"} else []
        self._append(row, [*changes, {"type": "run-state", "state": state}])

    def control(self, run_id, action, *, version=None, foreground=0):
        """Pause, resume or cancel one run. Resuming a paused job needs a free slot."""
        with self.db:
            if action == "resume":
                self._admission_lock()
            row = self.row(run_id, locked=True)
            if not row:
                raise RunConflict("问答任务已删除。")
            state = row["state"]
            if action == "pause" and state in {"queued", "running"}:
                self._transition(row, "paused" if state == "queued" else "pausing", lease=row["lease_until"])
            elif action == "resume" and state == "paused":
                if version != json.loads(row["request"])["indexVersion"]:
                    raise RunConflict("源码版本已变化，请停止原任务后重新提问。")
                self.require_capacity(foreground)
                self._transition(row, "queued")
            elif action == "stop" and state in ACTIVE:
                self._transition(row, "cancelled")
                operations.event("chat.finished", db=self.db, identifier=run_id, outcome="cancelled")
            elif (action == "pause" and state in {"paused", "pausing"}
                  or action == "resume" and state in {"queued", "running"}
                  or action == "stop" and state == "cancelled"):
                pass
            else:
                raise RunConflict("任务当前状态不支持此操作。")
            return self.view(self.row(run_id))

    def dispatchable(self, limit=8):
        """Reserve a short delivery window. A later sweep retries failed or lost sends."""
        with self.db:
            now = self.clock()
            rows = self.db.execute("""
                SELECT id FROM chat_runs WHERE dispatch_after<=?
                AND (state='queued' OR (state IN ('running','pausing') AND lease_until<=?))
                ORDER BY updated_at LIMIT ?""" + (self.lock + " SKIP LOCKED" if self.lock else ""),
                (now, now, limit)).fetchall()
            retry_after = now + DISPATCH_SECONDS
            ids = [run_id for run_id, in rows]
            if ids:
                self.db.executemany("UPDATE chat_runs SET dispatch_after=? WHERE id=?",
                                    [(retry_after, run_id) for run_id in ids])
            return [(run_id, retry_after) for run_id in ids]

    def delivered(self, run_id, reservation):
        # Let a successfully enqueued task wait behind work without publishing it every sweep.
        # Claiming or controlling the run invalidates the reservation.
        self.db.execute("UPDATE chat_runs SET dispatch_after=? WHERE id=? AND dispatch_after=?",
                        (self.clock() + DELIVERY_SECONDS, run_id, reservation))

    def claim(self, run_id):
        """Acquire a fresh epoch for a runnable job or return None for an active lease or an ineligible state."""
        with self.db:
            row = self.row(run_id, locked=True)
            now = self.clock()
            if not row or row["state"] not in {"queued", "running", "pausing"} or row["lease_until"] > now:
                return None
            if row["state"] == "pausing":
                self._transition(row, "paused")
                return None
            epoch = row["epoch"] + 1
            self.db.execute("UPDATE chat_runs SET epoch=? WHERE id=?", (epoch, run_id))
            self._transition(row, "running", lease=now + LEASE_SECONDS)
            request = json.loads(row["request"])
            if row["state"] == "running":
                request["takeoverMs"] = max(0, int((now-row["lease_until"])*1000))
            else:
                request["queueMs"] = max(0, int((now-row["updated_at"])*1000))
            request["claimStage"] = "takeover" if row["state"] == "running" else "start"
            return epoch, request

    def _owned(self, run_id, epoch):
        row = self.row(run_id, locked=True)
        if (not row or row["epoch"] != epoch or row["state"] not in {"running", "pausing"}
                or row["lease_until"] <= self.clock()):
            raise RunUnavailable
        return row

    def heartbeat(self, run_id, epoch):
        with self.db:
            self._owned(run_id, epoch)
            self.db.execute("UPDATE chat_runs SET lease_until=? WHERE id=?", (self.clock() + LEASE_SECONDS, run_id))

    def boundary(self, run_id, epoch):
        with self.db:
            row = self._owned(run_id, epoch)
            if row["state"] == "running":
                return
            self._transition(row, "paused")
        raise RunUnavailable

    def steps(self, run_id):
        return [(name, json.loads(result)) for name, result in self.db.execute(
            "SELECT name,result FROM chat_run_steps WHERE run_id=? ORDER BY position", (run_id,)).fetchall()]

    def preview(self, run_id, epoch, text):
        """Append a replaceable draft for SSE replay without committing an answer or advancing a step."""
        with self.db:
            row = self._owned(run_id, epoch)
            if row["state"] == "running":
                self._append(row, [{"type": "answer-preview", "text": text}])

    def retry_events(self, run_id):
        """Recover the run-wide retry budget and any unfinished backoff after a worker restart."""
        return [json.loads(payload) for payload, in self.db.execute(
            f"SELECT payload FROM chat_run_events WHERE run_id=? AND {self.store.field('payload', 'type')} "
            "IN ('retry-wait','retry-start') ORDER BY seq", (run_id,)).fetchall()]

    def retry_event(self, run_id, epoch, event):
        """Publish retry progress immediately, fenced by the same lease as answer checkpoints."""
        with self.db:
            self._append(self._owned(run_id, epoch), [event])

    def checkpoint(self, run_id, epoch, position, name, result, events):
        """Persist a step and its events together, rejecting expired or superseded workers."""
        with self.db:
            row = self._owned(run_id, epoch)
            self.db.execute("INSERT INTO chat_run_steps VALUES (?,?,?,?)", (run_id, position, name, dumps(result)))
            self._append(row, events)

    def complete(self, run_id, epoch, payload, events):
        """Commit the turn with its terminal event, or return None if a pause won the race."""
        with self.db:
            row = self._owned(run_id, epoch)
            if row["state"] == "pausing":
                self._transition(row, "paused")
                return None
            run = self.view(row)
            repo = self.db.execute("SELECT metadata FROM repositories WHERE id=?" +
                                   (" FOR SHARE" if self.lock else ""), (run["repo"],)).fetchone()
            if not repo or json.loads(repo[0])["indexVersion"] != run["indexVersion"]:
                raise ValueError("源码版本已变化，请重新提问。")
            ledger = self.trajectory.steps(run_id)
            if ledger:
                payload = {**payload, "executionVersion": 1, "executionSteps": ledger}
            saved = self.store.add_chat(run["repo"], {**payload, "runId": run_id, "operationId":run_id}, run["sessionId"], in_transaction=True)
            self.db.execute("UPDATE chat_runs SET state='done',lease_until=0 WHERE id=?", (run_id,))
            self._append(row, [*events, {"type": "done", "result": saved}])
            self._clear_checkpoints(run_id)
            finished = operations.event("chat.finished", db=self.db, identifier=run_id, after_commit=True, outcome="success", attempt=epoch,
                             duration_ms=int(1000*(self.clock()-json.loads(row["request"]).get("submittedAt",row["updated_at"]))))
        operations.publish(finished)
        return saved

    def fail(self, run_id, epoch, message):
        """Fence the worker, persist the error and release checkpoints before publishing failure."""
        with self.db:
            row = self._owned(run_id, epoch)
            self.db.execute("UPDATE chat_runs SET state='failed',lease_until=0 WHERE id=?", (run_id,))
            changes = self.trajectory.interrupt(run_id, "failed", self.clock(), message)
            self._append(row, [*changes, {"type": "error", "error": message}])
            finished = operations.event("chat.finished", db=self.db, identifier=run_id, after_commit=True, outcome="failed", attempt=epoch)
            self._clear_checkpoints(run_id)

        operations.publish(finished)

    def _clear_checkpoints(self, run_id):
        """Release execution-only state after the terminal answer or failure is committed."""
        for table in ("chat_run_steps", "chat_graph_snapshots", "chat_graph_writes"):
            self.db.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))

    def events(self, run_id, after, limit=100):
        return [{"seq": seq, **json.loads(payload)} for seq, payload in self.db.execute(
            "SELECT seq,payload FROM chat_run_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
            (run_id, after, limit)).fetchall()]

    def prune(self, max_age=86400):
        with self.db:
            cutoff = self.clock() - max_age
            ids = [run_id for run_id, in self.db.execute(
                f"SELECT id FROM chat_runs WHERE state NOT IN {ACTIVE_SQL} AND seq>0 AND updated_at<?", (cutoff,)).fetchall()]
            if ids:
                for table in ("chat_run_steps", "chat_graph_snapshots", "chat_graph_writes", "chat_run_events"):
                    self.db.executemany(f"DELETE FROM {table} WHERE run_id=?", [(run_id,) for run_id in ids])
                self.db.executemany("UPDATE chat_runs SET seq=0 WHERE id=?", [(run_id,) for run_id in ids])
                # Keep the original run identity for duplicate start requests.

