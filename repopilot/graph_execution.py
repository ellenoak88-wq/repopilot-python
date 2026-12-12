"""Run the investigation with LangGraph's Functional API and workspace-scoped durable tasks."""
import json
from langchain_core.runnables import RunnableConfig

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple, WRITES_IDX_MAP
from langgraph.func import entrypoint, task

from . import telemetry


DDL = """
CREATE TABLE IF NOT EXISTS chat_graph_snapshots (
    run_id TEXT NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
    id TEXT NOT NULL, parent TEXT, kind TEXT NOT NULL, body BYTEA NOT NULL, metadata TEXT NOT NULL,
    PRIMARY KEY(run_id,id));
CREATE TABLE IF NOT EXISTS chat_graph_writes (
    run_id TEXT NOT NULL REFERENCES chat_runs(id) ON DELETE CASCADE,
    snapshot TEXT NOT NULL, task_id TEXT NOT NULL, idx INTEGER NOT NULL, path TEXT NOT NULL,
    channel TEXT NOT NULL, kind TEXT NOT NULL, body BYTEA NOT NULL,
    PRIMARY KEY(run_id,snapshot,task_id,idx));
"""


class RunSaver(BaseCheckpointSaver):
    """Persist a single root graph under the same database lease and transaction as its UI events."""
    def __init__(self, progress):
        super().__init__()
        self.progress = progress
        self.db = progress.runs.db
        self.run_id = progress.run_id

    def config(self, snapshot=None) -> RunnableConfig:
        """Bind this checkpoint to the run thread and optional snapshot ID."""
        fields = {"thread_id": self.run_id, "checkpoint_ns": ""}
        if snapshot:
            fields["checkpoint_id"] = snapshot
        return {"configurable": fields}

    async def aget_tuple(self, config):
        """Restore a snapshot with LangGraph's completed task writes in deterministic order."""
        snapshot = config.get("configurable", {}).get("checkpoint_id")
        query = "SELECT id,parent,kind,body,metadata FROM chat_graph_snapshots WHERE run_id=?"
        row = (self.db.execute(query + " AND id=?", (self.run_id, snapshot)) if snapshot else
               self.db.execute(query + " ORDER BY id DESC LIMIT 1", (self.run_id,))).fetchone()
        if not row:
            return None
        sid, parent, kind, body, metadata = row
        writes = self.db.execute("SELECT task_id,channel,kind,body FROM chat_graph_writes "
                                 "WHERE run_id=? AND snapshot=? ORDER BY path,task_id,idx", (self.run_id, sid))
        return CheckpointTuple(self.config(sid), self.serde.loads_typed((kind, bytes(body))),
                               json.loads(metadata), self.config(parent) if parent else None,
                               [(tid, ch, self.serde.loads_typed((k, bytes(b)))) for tid, ch, k, b in writes])

    async def aput(self, config, checkpoint, metadata, new_versions) -> RunnableConfig:
        """Save complete channel values for this sequential graph before advancing to another superstep."""
        sid = checkpoint["id"]
        kind, body = self.serde.dumps_typed(checkpoint)
        with self.db:
            self.progress.runs._owned(self.run_id, self.progress.epoch)
            self.db.execute("INSERT INTO chat_graph_snapshots VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                            (self.run_id, sid, config.get("configurable", {}).get("checkpoint_id"), kind, body,
                             json.dumps(metadata)))
        return self.config(sid)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        """Commit task returns and their buffered browser events together, including on worker takeover."""
        sid = config.get("configurable", {})["checkpoint_id"]
        with self.db:
            row = self.progress.runs._owned(self.run_id, self.progress.epoch)
            for index, (channel, value) in enumerate(writes):
                idx = WRITES_IDX_MAP.get(channel, index)
                kind, body = self.serde.dumps_typed(value)
                conflict = ("DO NOTHING" if idx >= 0 else
                            "DO UPDATE SET channel=excluded.channel,kind=excluded.kind,body=excluded.body")
                inserted = self.db.execute("INSERT INTO chat_graph_writes VALUES (?,?,?,?,?,?,?,?) "
                                           "ON CONFLICT(run_id,snapshot,task_id,idx) " + conflict + " RETURNING idx",
                                           (self.run_id, sid, task_id, idx, task_path, channel, kind, body)).fetchone()
                if inserted and channel == "__return__" and isinstance(value, dict) and value.get("stepName"):
                    self.progress.runs._append(row, value["events"])


async def graph_step(progress, name, operation):
    """Let LangGraph memoize a named unit of external work and signal replay to the investigation."""
    await progress.boundary()
    executed = False

    @task(name="step_" + name.replace(":", "_"))
    async def perform():
        nonlocal executed
        executed = True
        result = await operation()
        events, progress.events = progress.events, []
        return {"stepName": name, "value": result, "events": events}

    saved = await perform()
    if saved["stepName"] != name:
        raise ValueError("当前版本无法恢复原问答的 LangGraph 步骤。")
    progress.position += 1
    if not executed:
        telemetry.record_replay(name)
    return saved["value"], not executed


async def run_graph(progress, investigate):
    """Resume the same run ID, including a completed graph awaiting final answer commit."""
    saver = RunSaver(progress)

    @entrypoint(checkpointer=saver)
    async def investigation(run_id: str) -> dict:
        answer = await investigate()
        return {"answer": answer, "events": progress.events.copy()}

    config = saver.config()
    prior = await saver.aget_tuple(config)
    if prior:
        progress.replay_limit = sum(ch == "__return__" and isinstance(v, dict) and "stepName" in v
                                    for _, ch, v in prior.pending_writes or ())
        state = await investigation.aget_state(config)
        if not state.next and isinstance(state.values, dict) and "answer" in state.values:
            return state.values
    return await investigation.ainvoke(None if prior else progress.run_id, config, durability="sync")
