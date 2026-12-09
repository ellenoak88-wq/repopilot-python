"""Execute a fenced run and replay completed calls without repeating their side effects."""
import asyncio
import logging

from . import telemetry
from .chat_runs import RunUnavailable


PREVIEW_LENGTH = 160
PREVIEW_INCREMENT = 40


class Progress:
    """Replay committed steps and publish a bounded answer prefix while the model is working."""
    def __init__(self, runs, run_id, epoch, updates):
        self.runs, self.run_id, self.epoch, self.updates = runs, run_id, epoch, updates
        self.saved = runs.steps(run_id)
        self.retry_history = runs.retry_events(run_id)
        self.position = 0
        self.events = []
        self.prefix = ""
        self.sent_length = 0
        self.preview_changed = asyncio.Event()

    def observe(self, event, parts=()):
        """Publish observable step changes immediately; completed checkpoints are never executed twice."""
        if self.position >= len(self.saved):
            self.runs.observe(self.run_id, self.epoch, event, parts)
            self.preview_changed.set()

    def emit(self, event):
        if self.position < len(self.saved):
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
        if self.position >= len(self.saved) and text:
            self.runs.preview(self.run_id, self.epoch, text[:PREVIEW_LENGTH])
            self.preview_changed.set()

    async def boundary(self):
        self.runs.boundary(self.run_id, self.epoch)

    async def step(self, name, operation):
        """Return (result, replayed), storing a fresh result and its events within the same checkpoint."""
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


async def execute_run(runs, answers, updates, run_id, after_save, *, signals=None):
    """Claim one job, renew its lease during generation and commit only while still its owner."""
    claim = runs.claim(run_id)
    try:
        if not claim:
            return
        epoch, request = claim
        with telemetry.chat_run(signals, request.get("trace", {})):
            progress = Progress(runs, run_id, epoch, updates)

            progress.original_question = request["question"]

            async def answer():
                result = await answers.answer(request, on_event=progress.emit, progress=progress)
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
                    logging.getLogger(__name__).exception("Chat worker failed")
                try:
                    runs.fail(run_id, epoch, str(error) if isinstance(error, ValueError) else "问答任务失败，请重试。")
                except RunUnavailable:
                    pass
            finally:
                for pending in (watcher, task):
                    pending.cancel()
                await asyncio.gather(watcher, task, return_exceptions=True)
            if saved:
                await updates.publish(saved["sessionId"])
                await after_save(request, saved)
    finally:
        await updates.publish("run:" + run_id)

