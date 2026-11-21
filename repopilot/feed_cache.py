"""Disposable hot copies of public discovery feeds. PostgreSQL owns the snapshots."""
import json
import logging
import math
import time
from datetime import datetime

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError


class FeedCache:
    def __init__(self, url, *, prefix='repopilot:discovery:v1:'):
        self.client = Redis.from_url(url, socket_connect_timeout=0.2, socket_timeout=0.2,
                                     retry=Retry(NoBackoff(), 0))
        self.prefix = prefix
        self.retry_after = 0.0

    def unavailable(self):
        if time.monotonic() >= self.retry_after:
            logging.getLogger(__name__).warning('Redis 榜单缓存不可用，暂时直接读取数据库')
        self.retry_after = time.monotonic() + 5

    async def read(self, key, now, ttl, *, latest_fetch):
        if time.monotonic() < self.retry_after:
            return None
        try:
            raw = await self.client.get(self.prefix + key)
            if raw is not None:
                feed = json.loads(raw)
                if (not isinstance(feed, dict) or
                        [feed.get(k) for k in ('source','language','since','topic')] != json.loads(key) or
                        not isinstance(feed.get('items'), list) or
                        not all(isinstance(i, dict) and isinstance(i.get('id'), str) for i in feed['items'])):
                    return None
                fetched = datetime.fromisoformat(feed['fetchedAt']).timestamp()
                # An earlier Redis write may have failed after PostgreSQL committed.
                if fetched + 1e-6 >= latest_fetch and -1e-6 <= now - fetched < ttl:
                    return feed
        except (RedisError, OSError):
            self.unavailable()
        except (KeyError, TypeError, ValueError, OverflowError):
            pass  # Malformed copies are misses and will be replaced from the database.
        return None

    async def write(self, key, feed, remaining):
        seconds = math.floor(remaining)
        if seconds <= 0 or time.monotonic() < self.retry_after:
            return
        try:
            await self.client.set(self.prefix + key, json.dumps(feed, ensure_ascii=False), ex=seconds)
        except (RedisError, OSError):
            self.unavailable()

    async def close(self):
        await self.client.aclose()
