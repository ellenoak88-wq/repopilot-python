"""Bound chat retries and coordinate model health across web and worker processes."""
import asyncio
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import math
import random
import re
import time

import httpx


MAX_RETRIES = 2
MAX_WAIT = 30
FAILURE_WINDOW = 30
FAILURE_THRESHOLD = 3
OPEN_SECONDS = 30
PROBE_LEASE = 125  # Longer than the 120-second model request deadline.


class ModelUnavailable(ValueError):
    """Return a user-safe failure and optional minimum delay before another request."""

    def __init__(self, message, *, delay=0, limited=False):
        super().__init__(message)
        self.delay = delay
        self.limited = limited


class TransientFailure(ModelUnavailable):
    """An upstream failure that counts toward the breaker, even when replay is unsafe."""

    stream_started = False


class InterruptedStream(TransientFailure):
    """Count an incomplete provider stream without replaying already visible content."""

    stream_started = True


class ProviderRequestError(ValueError):
    """Describe a rejected request with safe protocol metadata, never upstream prose or request values."""

    def __init__(self, status, detail, message):
        # These fields enter durable, user-visible run events. Only emit known protocol identifiers.
        codes = {"invalid_request_error", "invalid_request", "invalid_parameter", "invalid_value",
                 "invalid_type", "unsupported_value", "unsupported_parameter", "missing_required_parameter",
                 "invalid_tool_calls", "context_length_exceeded", "empty_array", "array_above_max_length",
                 "array_below_min_length", "invalid_request_body", "invalid_format", "unprocessable_entity"}
        fields = {"messages", "input", "tools", "tool_choice", "tool_calls", "tool_call_id", "role", "content",
                  "function", "arguments", "name", "parameters", "type", "id", "reasoning", "reasoning_content",
                  "reasoning_effort", "model", "stream", "stream_options", "include_usage", "max_tokens",
                  "max_completion_tokens", "max_output_tokens", "temperature", "response_format", "strict"}
        code = next((str(v) for v in (detail.get("code"), detail.get("type"))
                     if type(v) in (str, int) and (str(v) in codes or re.fullmatch(r"[0-9]{1,6}", str(v)))), None)
        param = detail.get("param")
        safe_path = isinstance(param, str) and len(param) <= 120 and re.fullmatch(
            r"[a-z_]+(?:(?:\.\d{1,5}|\[\d{1,5}\])|\.[a-z_]+)*", param
        ) and all(word in fields for word in re.findall(r"[a-z_]+", param))
        self.tool_choice_error = (param == "tool_choice" or
                                  (not param and bool(re.search(r"tool[_ ]choice|forced tool|named tool", message, re.I))))
        parts = [f"HTTP {status}"]
        if code:
            parts.append(f"错误码 {code}")
        if safe_path:
            parts.append(f"参数 {param}")
        super().__init__("模型服务拒绝了请求（" + "，".join(parts) + "）。")


def classify_provider_error(detail, *, streamed=False, delay=0):
    """Recognize structured provider errors, including errors inside a successful HTTP stream."""
    if not isinstance(detail, dict):
        return
    codes = (detail.get("code"), detail.get("type"))
    if any(code in ("insufficient_quota", "billing_hard_limit_reached", "insufficient_balance") for code in codes):
        raise ValueError("模型服务额度已用尽，请补充额度后重试。")
    limited = any(code in ("rate_limit_exceeded", "rate_limit_error") for code in codes)
    if limited or any(code in ("server_error", "overloaded_error") for code in codes):
        error = InterruptedStream if streamed else TransientFailure
        raise error("模型服务暂时限流。" if limited else "模型服务暂时不可用。", limited=limited, delay=delay)


def retry_after(value):
    """Convert an HTTP Retry-After delta or date to nonnegative seconds."""
    if not value:
        return 0
    try:
        if value.strip().isascii() and value.strip().isdigit():
            return min(int(value), 2**31)
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


async def check_response(response):
    """Classify HTTP errors without exposing credentials or provider response text."""
    from . import operations
    status = response.status_code
    if status == 429:
        operations.event("model.rate_limited", status=status, outcome="failed")
    if response.is_success:
        return
    if status == 402:
        raise ValueError("模型服务额度不足，请检查服务商账户。")
    delay = retry_after(response.headers.get("Retry-After"))
    if status in (400, 422, 429):
        body = bytearray()
        async for part in response.aiter_bytes(chunk_size=4096):
            body.extend(part)
            if len(body) > 16384:
                break
        try:
            error = json.loads(body).get("error", {}) if len(body) <= 16384 else {}
            message = error.get("message", "") if isinstance(error, dict) else ""
        except (ValueError, AttributeError, RecursionError):
            error = {}
            message = body[:16384].decode(errors="replace")
        if not isinstance(error, dict):
            error = {}
        if status in (400, 422):
            raise ProviderRequestError(status, error, message if isinstance(message, str) else "")
        classify_provider_error(error, delay=delay)
    if status in (408, 429, 500, 502, 503, 504):
        raise TransientFailure("模型服务暂时限流。" if status == 429 else f"模型服务暂时不可用 ({status})。",
                               delay=delay, limited=status == 429)
    raise ValueError(f"模型服务请求失败 ({status})。请检查 API Key、模型名和接口地址。")


@dataclass
class CircuitState:
    """Version probe ownership so late requests cannot close a newer open circuit."""

    phase: str = "closed"
    epoch: int = 0
    until: float = 0
    failures: tuple = ()

    def transition(self, phase, until: float=0):
        logging.getLogger(__name__).info("Model circuit %s -> %s (epoch %s)", self.phase, phase, self.epoch + 1)
        self.phase, self.until, self.failures = phase, until, ()
        self.epoch += 1

    def check(self, now, quota):
        """Fail fast during cooldown or while another caller owns the probe."""
        if self.phase != "closed" and self.until > now:
            delay = math.ceil(self.until - now)
            message = ("模型服务正在验证恢复情况，请稍后重试。" if self.phase == "probe"
                       else f"模型服务正在冷却，请在 {delay} 秒后重试。")
            raise ModelUnavailable(message, delay=delay, limited=quota)


class ModelCircuits:
    """Store breaker state in short locked transactions shared by all chat workers."""

    def __init__(self, store=None):
        self.store = store
        self.local = {}
        self.table = ("public.model_circuits" if store and store.postgres and store.db.owner
                      else "model_circuits")

    def install(self):
        """Create shared health storage under the chat schema initialization lock."""
        if self.store is None:
            return
        self.store.db.execute(f"CREATE TABLE IF NOT EXISTS {self.table} (scope TEXT PRIMARY KEY, state TEXT NOT NULL)")

    @contextmanager
    def edit(self, scope):
        """Atomically inspect or update one scope, without holding locks over network I/O."""
        if self.store is None:
            yield self.local.setdefault(scope, CircuitState()), time.time()
            return
        db = self.store.db
        with db:
            db.execute(f"INSERT INTO {self.table} VALUES (?, '{{}}') ON CONFLICT(scope) DO NOTHING", (scope,))
            lock = " FOR UPDATE" if self.store.postgres else ""
            raw, now = db.execute(f"SELECT state,{self.clock_sql} FROM {self.table} WHERE scope=?" + lock,
                                  (scope,)).fetchone()
            state = CircuitState(**json.loads(raw))
            state.failures = tuple(state.failures)
            before = state.epoch, state.failures, state.until
            yield state, float(now)
            if before != (state.epoch, state.failures, state.until):
                db.execute(f"UPDATE {self.table} SET state=? WHERE scope=?", (json.dumps(asdict(state)), scope))

    @property
    def clock_sql(self):
        """Use the database clock for cooldowns shared by workers on different hosts."""
        if self.store is not None and self.store.postgres:
            return "EXTRACT(EPOCH FROM clock_timestamp())"
        return "(julianday('now')-2440587.5)*86400"

    def check_submission(self, endpoint, quota):
        """Check cooldowns without reserving a probe or creating a row for each submission."""
        if self.store is None:
            for scope in (endpoint, quota):
                if state := self.local.get(scope):
                    state.check(time.time(), scope == quota)
            return
        rows = self.store.db.execute(f"SELECT scope,state,{self.clock_sql} FROM {self.table} WHERE scope IN (?,?)",
                                     (endpoint, quota)).fetchall()
        for scope, raw, now in rows:
            CircuitState(**json.loads(raw)).check(float(now), scope == quota)

    @contextmanager
    def admission(self, scope, *, quota):
        """Admit one probe after cooldown and ignore stale results from earlier epochs."""
        with self.edit(scope) as (state, now):
            state.check(now, quota)
            if state.phase != "closed":
                state.transition("probe", now + PROBE_LEASE)
            epoch, probing = state.epoch, state.phase == "probe"
        try:
            yield
        except BaseException as exc:
            with self.edit(scope) as (state, now):
                if isinstance(exc, TransientFailure) and exc.limited == quota and epoch == state.epoch:
                    failures = tuple(t for t in state.failures if t >= now - FAILURE_WINDOW) + (now,)
                    if quota or probing or exc.delay or len(failures) >= FAILURE_THRESHOLD:
                        state.transition("open", now + max(exc.delay, 2 if quota else OPEN_SECONDS))
                        exc.delay = max(exc.delay, math.ceil(state.until - now))
                    else:
                        state.failures = failures
                elif isinstance(exc, TransientFailure) and exc.limited == quota and state.phase == "open" and exc.delay:
                    state.until = max(state.until, now + exc.delay)
                elif probing and epoch == state.epoch:
                    # Cancellation or an unrelated refusal leaves recovery unverified.
                    state.transition("open", now)
            raise
        else:
            with self.edit(scope) as (state, _):
                if state.epoch == epoch:
                    if probing:
                        state.transition("closed")
                    else:
                        state.failures = ()


class ChatRetry:
    """Share retry count and cumulative wait across all model rounds of one answer."""

    def __init__(self, config, circuits, *, prior=()):
        endpoint = config["base"].rstrip("/") + "\n" + config["model"]
        self.endpoint = hashlib.sha256(endpoint.encode()).hexdigest()
        self.quota = hashlib.sha256((endpoint + "\n" + config["key"]).encode()).hexdigest()
        self.circuits = circuits
        waits = [event for event in prior if event["type"] == "retry-wait"]
        self.count = len(waits)
        self.waited = sum(e["delay"] for e in waits)
        self.pending = prior[-1] if prior and prior[-1]["type"] == "retry-wait" else None

    def check_submission(self):
        """Reject a new chat during cooldown without consuming the next worker's probe."""
        self.circuits.check_submission(self.endpoint, self.quota)

    @contextmanager
    def attempt(self):
        """Check credential quota and endpoint health before dispatching a model call."""
        with self.circuits.admission(self.quota, quota=True), self.circuits.admission(self.endpoint, quota=False):
            yield

    async def run(self, operation, emit, checkpoint):
        """Retry a failed call before streaming starts, honoring cancellation and the run budget."""
        while True:
            retrying = self.pending is not None
            if self.pending:
                await asyncio.sleep(max(0, min(self.pending["delay"], self.pending["until"] - time.time())))
            if checkpoint:
                await checkpoint()
            if self.pending:
                emit({"type": "retry-start", "attempt": self.count})
                self.pending = None
            try:
                with self.attempt():
                    result = await operation()
                if retrying:
                    emit({"type": "retry-end"})
                return result
            except TransientFailure as exc:
                from . import operations
                operations.event("model.attempt_failed", outcome="failed", attempt=self.count+1,
                                 reason_code="rate_limited" if exc.limited else type(exc.__cause__ or exc).__name__)
                if exc.stream_started:
                    raise
                if self.count >= MAX_RETRIES:
                    raise ModelUnavailable(f"{exc} 已达到 {MAX_RETRIES} 次自动重试上限。",
                                           delay=exc.delay, limited=exc.limited) from exc
                minimum = max(exc.delay, 2 ** (self.count + 1))
                remaining = MAX_WAIT - self.waited
                if minimum > remaining:
                    raise ModelUnavailable(f"{exc} 请在 {math.ceil(minimum)} 秒后重试。",
                                           delay=math.ceil(minimum), limited=exc.limited) from exc
                delay = min(remaining, minimum + random.uniform(0, 0.4))
                self.count += 1
                self.waited += delay
                self.pending = {"type": "retry-wait", "attempt": self.count, "limit": MAX_RETRIES, "delay": delay,
                                "until": time.time() + delay, "reason": str(exc)}
                operations.event("model.retry", attempt=self.count)
                emit(self.pending)
