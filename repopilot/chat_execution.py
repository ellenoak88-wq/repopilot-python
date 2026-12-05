"""Execute a fenced run and replay completed calls without repeating their side effects."""
import asyncio
import logging

from . import telemetry
from .chat_runs import RunUnavailable


class Progress:
    """Replay committed steps in order and buffer outgoing events until the next checkpoint."""
    def __init__(self, runs, run_id, epoch, updates):
        self.runs, self.run_id, self.epoch, self.updates = runs, run_id, epoch, updates
        self.saved = runs.steps(run_id)
        self.position = 0
        self.events = []

    def emit(self, event):
        if self.position < len(self.saved):
            return
        if event["type"] == "delta" and self.events and self.events[-1]["type"] == "delta":
            self.events[-1]["delta"] += event["delta"]
        else:
            self.events.append(event)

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

            async def answer():
                result = await answers.answer(request, on_event=progress.emit, progress=progress)
                await progress.boundary()
                return runs.complete(run_id, epoch, answers.payload(request, result), progress.events)

            async def heartbeats():
                while True:
                    await asyncio.sleep(1)
                    runs.heartbeat(run_id, epoch)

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

