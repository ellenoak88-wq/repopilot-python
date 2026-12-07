"""Redis wakes session readers; durable revisions cover missed or duplicate notices."""
import asyncio
from time import monotonic

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from .workspace import active


class SessionUpdates:
    def __init__(self, url):
        self.redis = Redis.from_url(url, socket_connect_timeout=0.5, socket_timeout=1,
                                    retry=Retry(NoBackoff(), 0)) if url else None

    @staticmethod
    def channel(session_id):
        """Keep Redis wakeups private even when two clients submit the same run UUID."""
        owner = active.get()
        prefix = f"repopilot:sessions:v1:{owner}:" if owner else "repopilot:sessions:v1:"
        return prefix + session_id

    async def publish(self, session_id):
        if self.redis:
            try:
                await self.redis.publish(self.channel(session_id), "changed")
            except (RedisError, OSError):
                pass  # Committed messages will be picked up by the next revision check.

    async def wait(self, session_id, changes, *, timeout=18.0, poll=2.0):
        deadline = monotonic() + timeout
        if (result := changes()) is not None:
            return result
        if self.redis:
            try:
                async with self.redis.pubsub() as sub:
                    await sub.subscribe(self.channel(session_id))
                    while (remaining := deadline - monotonic()) > 0:
                        event = await sub.get_message(timeout=min(remaining, 6.0))
                        # Recheck on subscribe ACK, on notification, and on idle timeout.
                        if event is None or event["type"] in ("subscribe", "message"):
                            if (result := changes()) is not None:
                                return result
                return None
            except (RedisError, OSError):
                pass
        while (remaining := deadline - monotonic()) > 0:
            await asyncio.sleep(min(poll, remaining))
            if (result := changes()) is not None:
                return result
        return None

    async def close(self):
        if self.redis:
            await self.redis.aclose()
