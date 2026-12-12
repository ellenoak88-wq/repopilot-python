"""Execute a fenced run and replay completed calls without repeating their side effects."""
import asyncio
from time import monotonic

from . import operations, telemetry
from .chat_runs import RunUnavailable
from .graph_execution import graph_step, run_graph


PREVIEW_LENGTH = 160
PREVIEW_INCREMENT = 40


class Progress:
    """Replay committed steps and publish a bounded answer prefix while the model is working."""
    def __init__(self, runs, run_id, epoch, updates, *, graph=False):
        self.runs, self.run_id, self.epoch, self.updates = runs, run_id, epoch, updates
        self.graph = graph
        self.saved = [] if graph else runs.steps(run_id)
        self.replay_limit = len(self.saved)
        self.retry_history = runs.retry_events(run_id)
        self.position = 0
        self.events = []
        self.prefix = ""
        self.sent_length = 0
        self.first_output = False
        self.original_question = ""
        self.submitted_at = runs.clock()
        self.preview_changed = asyncio.Event()

    def observe(self, event, parts=()):
        """Publish observable step changes immediately; completed checkpoints are never executed twice."""
        if self.position >= self.replay_limit:
            self.runs.observe(self.run_id, self.epoch, event, parts)
            self.preview_changed.set()

    def emit(self, event):
        if self.position < self.replay_limit:
            return
        if event["type"] in {"retry-wait", "retry-start", "retry-end", "usage"}:
            self.runs.retry_event(self.run_id, self.epoch, event)
            self.preview_changed.set()
        elif event["type"] == "answer-reset":
            if self.prefix:
                self.runs.preview(self.run_id, self.epoch, "")
                self.preview_changed.set()
            self.prefix = ""
            self.sent_length = 0
        elif event["type"] == "delta":
            self.prefix += event["delta"][:PREVIEW_LENGTH - len(self.prefix)]
            size = len(self.prefix)
            if size > self.sent_length and (not self.sent_length or size == PREVIEW_LENGTH
                                             or size - self.sent_length >= PREVIEW_INCREMENT):
                self.show_preview(self.prefix)
                self.sent_length = size
        else:
            self.events.append(event)

    def show_preview(self, text):
        """Publish an absolute preview so redelivery or a revised finding cannot duplicate text."""
        if self.position >= self.replay_limit and text:
            self.runs.preview(self.run_id, self.epoch, text[:PREVIEW_LENGTH])
            if not self.first_output:
                self.first_output = True
                operations.event("chat.first_output", attempt=self.epoch, first_output_ms=int((self.runs.clock()-self.submitted_at)*1000))
            self.preview_changed.set()

    async def boundary(self):
        self.runs.boundary(self.run_id, self.epoch)

    async def step(self, name, operation):
        """Return (result, replayed), storing a fresh result and its events within the same checkpoint."""
        if self.graph:
            return await graph_step(self, name, operation)
        await self.boundary()
        position = self.position
        if position < len(self.saved):
            expected, result = self.saved[position]
            if expected != name:
                raise ValueError("当前版本无法恢复原问答检查点，请重新提问。")
            self.position += 1
            return result, True
        result = await operation()
        self.runs.checkpoint(self.run_id, self.epoch, position, name, result, self.events)
        self.position += 1
        self.events.clear()
        await self.updates.publish("run:" + self.run_id)
        return result, False


async def execute_run(runs, answers, updates, run_id, *, signals=None):
    """Claim one job, renew its lease during generation and commit only while still its owner."""
    claim = runs.claim(run_id)
    try:
        if not claim:
            return
        epoch, request = claim
        with operations.scope(run_id, request=request.get("requestId")), telemetry.chat_run(signals, request.get("trace", {}), run_id=run_id, session_id=request.get("sessionId")):
            started = monotonic()
            operations.event("chat.claimed", db=runs.db, attempt=epoch, stage=request["claimStage"],
                             queue_ms=request.get("queueMs"), takeover_ms=request.get("takeoverMs"))
            telemetry.capture("input", request["question"])
            progress = Progress(runs, run_id, epoch, updates, graph=request.get("executor") == "langgraph-v1")

            progress.submitted_at = request.get("submittedAt", progress.submitted_at)
            progress.original_question = request["question"]

            async def investigate():
                return await answers.answer(request, on_event=progress.emit, progress=progress)

            async def answer():
                if progress.graph:
                    saved = await run_graph(progress, investigate)
                    result, progress.events = saved["answer"], saved["events"]
                else:
                    result = await investigate()
                await progress.boundary()
                return runs.complete(run_id, epoch, answers.payload(request, result), progress.events)

            async def heartbeats():
                while True:
                    try:
                        await asyncio.wait_for(progress.preview_changed.wait(), timeout=1)
                    except TimeoutError:
                        pass
                    runs.heartbeat(run_id, epoch)
                    if progress.preview_changed.is_set():
                        progress.preview_changed.clear()
                        await updates.publish("run:" + run_id)

            task = asyncio.create_task(answer())
            watcher = asyncio.create_task(heartbeats())
            saved = None
            try:
                done, _ = await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    saved = task.result()
                else:
                    watcher.result()
            except RunUnavailable:
                pass
            except Exception as error:
                if not isinstance(error, ValueError):
                    operations.event("chat.worker_error", reason_code=type(error).__name__, outcome="failed")
                try:
                    runs.fail(run_id, epoch, str(error) if isinstance(error, ValueError) else "问答任务失败，请重试。")
                except RunUnavailable:
                    pass
            finally:
                for pending in (watcher, task):
                    pending.cancel()
                await asyncio.gather(watcher, task, return_exceptions=True)
                if signals and hasattr(signals, "execution_duration"):
                    signals.execution_duration.record(monotonic() - started)
            if saved:
                telemetry.capture("output", saved["answer"])
                await updates.publish(saved["sessionId"])
    finally:
        await updates.publish("run:" + run_id)

