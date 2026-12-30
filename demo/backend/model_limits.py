"""Process-wide admission and bounded retries for synchronous model requests."""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import math
import os
import random
import re
import ssl
import threading
import time

import httpx


def _integer(name, default, minimum, maximum):
    raw = os.getenv(name, '')
    if re.fullmatch(r'0|[1-9][0-9]{0,4}', raw) and minimum <= int(raw) <= maximum:
        return int(raw)
    return default


@dataclass(frozen=True)
class ModelLimits:
    concurrency: int
    interval: float
    retries: int

    @classmethod
    def configured(cls):
        return cls(_integer('A23_MODEL_MAX_CONCURRENCY', 4, 1, 16),
                   _integer('A23_MODEL_MIN_INTERVAL_MS', 200, 0, 60000) / 1000,
                   _integer('A23_MODEL_MAX_RETRIES', 2, 0, 3))


# A chunk can outlive its supervisory future when an SDK call is stuck.
# Even then it must never start another request or retry.
_chunk = ContextVar('model_chunk', default=None)
_parallel_first = ContextVar('parallel_first', default=False)
_MAX_BACKOFF = 30.0
_POLL = 0.05


@contextmanager
def chunk_budget(deadline, stopped, *, on_throttle=None, parallel=False):
    token = _chunk.set((deadline, stopped, on_throttle, parallel))
    try:
        yield
    finally:
        _chunk.reset(token)


def first_parallel_attempt():
    """Only a replayable multi-chunk request with retry capacity can use a shorter handshake."""
    return _parallel_first.get()


def _check_active():
    from backend.file_storage import current_parse
    chunk = _chunk.get()
    run = current_parse.get()
    if ((chunk and (chunk[1].is_set() or time.monotonic() >= chunk[0]))
            or (run and run.stopped())):
        raise TimeoutError('Parsing has stopped.')


class RequestGate:
    """Each attempt joins the tail. Backoff never occupies a request slot."""
    def __init__(self):
        self._condition = threading.Condition()
        self._waiting = deque()
        self._active = 0
        self._last_start = -math.inf
        self._cooldown = 0.0

    def defer(self, delay):
        with self._condition:
            self._cooldown = max(self._cooldown, time.monotonic() + delay)

    def _delay(self, policy):
        return max(self._cooldown, self._last_start + policy.interval) - time.monotonic()

    @contextmanager
    def slot(self, policy, *, retry, model):
        from backend.file_storage import current_parse
        from backend.model_usage import reserve
        ticket = object()
        with self._condition:
            self._waiting.append(ticket)
        admitted = False
        try:
            while True:
                _check_active()
                with self._condition:
                    first = self._waiting[0] is ticket
                    delay = self._delay(policy)
                    if not first or self._active >= policy.concurrency or delay > 0:
                        self._condition.wait(min(_POLL, delay) if first and delay > 0 else _POLL)
                        continue
                # Only the head reserves quota. Check cancellation and budget in
                # the same transaction, outside the condition and before pacing.
                run = current_parse.get()
                charge = reserve(run.task_id if run else None, retry=retry, check_active=_check_active, model=model)
                try:
                    with self._condition:
                        if self._delay(policy) > 0:  # A sibling received a 429.
                            continue
                        _check_active()
                        self._waiting.popleft()
                        self._active += 1
                        self._last_start = time.monotonic()
                        admitted = True
                        self._condition.notify_all()
                        break
                finally:
                    if not admitted:
                        charge.discard()
            yield charge
        finally:
            with self._condition:
                if admitted:
                    self._active -= 1
                else:
                    self._waiting.remove(ticket)
                self._condition.notify_all()


_gate = RequestGate()


def _retry_after(response):
    value = response.headers.get('Retry-After', '').strip()
    if not value:
        return 0.0
    try:
        delay = float(value)
    except ValueError:
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OSError, OverflowError):
            return 0.0
    return max(0.0, delay) if math.isfinite(delay) else 0.0


def _transient(exc):
    if not isinstance(exc, (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError)):
        return False
    cause = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return False
        cause = cause.__cause__
    return True


def _quota_exhausted(response):
    # Some compatible endpoints also use HTTP 429 for a permanent billing error.
    try:
        payload = response.json()
    except (ValueError, RecursionError):
        return False
    error = payload.get('error') if isinstance(payload, dict) else None
    return isinstance(error, dict) and any(
        error.get(field) in ('insufficient_quota', 'billing_hard_limit_reached')
        for field in ('code', 'type'))


def _backoff(attempt):
    return 0.5 * 2 ** attempt + random.uniform(0, 0.25)


def _wait(delay):
    end = time.monotonic() + delay
    while True:
        _check_active()
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_POLL, remaining))


def send_with_limits(send, *, replayable, model=''):
    """Replay only buffered requests. Leave final error sanitization to the caller."""
    from backend.model_usage import Budget, check_available
    policy = ModelLimits.configured()
    budget = Budget.configured()
    check_available(budget)
    if budget.tokens:
        # Token cost is only known after the reply. Serialize metered requests
        # so the next one sees its predecessor's actual reported consumption.
        policy = ModelLimits(1, policy.interval, policy.retries)
    retries = policy.retries if replayable else 0
    chunk = _chunk.get()
    parallel = bool(chunk and chunk[3] and retries and not budget.tokens and not budget.requests)
    for attempt in range(retries + 1):
        try:
            with _gate.slot(policy, retry=attempt > 0, model=model) as charge:
                token = _parallel_first.set(parallel and attempt == 0)
                try:
                    response = send()
                finally:
                    _parallel_first.reset(token)
                charge.record(response)
                if response.status_code != 429:
                    return response
                chunk = _chunk.get()
                if chunk and chunk[2]:
                    chunk[2]()
                requested = _retry_after(response)
                delay = max(requested, _backoff(attempt))
                _gate.defer(min(delay, _MAX_BACKOFF))
                if attempt == retries or requested > _MAX_BACKOFF or _quota_exhausted(response):
                    return response
                response.close()
        except httpx.TransportError as exc:
            if attempt == retries or not _transient(exc):
                raise
            delay = _backoff(attempt)
        check_available(budget)
        _wait(delay)
