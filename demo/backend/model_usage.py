"""Durable model attempt counts and reported token usage, without request content."""
from dataclasses import dataclass
from datetime import date
import json
import os
import re

import httpx
from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from backend import database
from backend.database import DailyModelBreakdown, DailyModelUsage, ParseTask, TaskModelUsage
from backend.model_endpoint import ModelRequestError


COUNTERS = ('requests', 'retries', 'reported_requests', 'total_tokens', 'input_tokens', 'output_tokens')


def safe_model(value):
    """Only simple model identifiers and tags may leave the request boundary."""
    if (not isinstance(value, str) or len(value) > 96 or '..' in value
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*(?::[A-Za-z0-9][A-Za-z0-9_.-]*)?', value)
            or re.match(r'[a-zA-Z]:', value)
            or re.search(r'(?i)(?:sk[-_]|hf_|AIza|gh[pousr]_|bearer|api[-_]?key|secret|token)', value)
            or re.search(r'(?i)\.(?:gguf|ggml|safetensors|bin|pt|onnx|pth|ckpt)$', value)
            or re.search(r'[A-Za-z0-9]{32,}', value)):
        return ''
    return value


def request_model(request):
    """Use the requested model even for HTTP errors. Never read a streaming body."""
    try:
        data = json.loads(request.content)
    except (ValueError, RecursionError, httpx.RequestNotRead):
        return ''
    model = safe_model(data.get('model')) if isinstance(data, dict) else ''
    for header in ('authorization', 'api-key', 'x-api-key'):
        key = request.headers.get(header, '').split(' ')[-1]
        if key and key not in ('local', 'lm-studio', 'ollama') and key in model:
            return ''
    return model


def setting(name, default, minimum, maximum):
    raw = os.getenv(name, '')
    if re.fullmatch(r'0|[1-9][0-9]{0,3}', raw) and minimum <= int(raw) <= maximum:
        return int(raw)
    return default


class BudgetExceeded(ModelRequestError):
    def __init__(self, reason):
        messages = {
            'requests': 'Daily model request budget reached.',
            'tokens': 'Daily model token budget reached.',
            'configuration': 'Invalid daily model budget configuration.',
        }
        super().__init__(messages[reason], 'budget_exceeded')


@dataclass(frozen=True)
class Budget:
    requests: int | None
    tokens: int | None
    invalid: bool = False

    @classmethod
    def configured(cls):
        values = []
        invalid = False
        for key in ('A23_DAILY_REQUEST_BUDGET', 'A23_DAILY_TOKEN_BUDGET'):
            raw = os.getenv(key, '')
            if raw in ('', '0'):
                values.append(None)
            elif re.fullmatch(r'[1-9][0-9]{0,11}', raw):
                values.append(int(raw))
            else:
                # A typo in an explicit limit must never silently disable protection.
                invalid = True
                values.append(None)
        return cls(*values, invalid=invalid)

    def reason(self, row):
        if self.invalid:
            return 'configuration'
        if row is not None:
            if self.requests and row.requests >= self.requests:
                return 'requests'
            if self.tokens and row.total_tokens >= self.tokens:
                return 'tokens'
        return None


def _day():
    return date.today().isoformat()


def public_usage(row):
    requests = row.requests if row else 0
    reported = row.reported_requests if row else 0
    return dict(requests=requests, retries=row.retries if row else 0,
                total_tokens=row.total_tokens if reported else None,
                reported_requests=reported, unreported_requests=requests - reported,
                input_tokens=row.input_tokens if row else None, output_tokens=row.output_tokens if row else None)


def today(db):
    day = _day()
    budget = Budget.configured()
    row = db.get(DailyModelUsage, day, populate_existing=True)
    reason = budget.reason(row)
    threshold = setting('A23_BUDGET_WARNING_PERCENT', 80, 0, 99)
    warnings = []
    if threshold and row and not reason:
        for name, used, limit in (('requests', row.requests, budget.requests),
                                  ('tokens', row.total_tokens, budget.tokens)):
            if limit and used * 100 >= threshold * limit:
                warnings.append(name)
    return dict(public_usage(row), date=day, request_limit=budget.requests, token_limit=budget.tokens,
                blocked=bool(reason), blocked_by=reason, warning_percent=threshold, warnings=warnings)


def _totals(db, ids, key):
    values = list(set(ids))
    fields = [func.sum(getattr(TaskModelUsage, name)).label(name) for name in COUNTERS]
    totals = {}
    for i in range(0, len(values), 500):
        stmt = select(key, *fields).where(key.in_(values[i:i + 500])).group_by(key)
        totals.update((row[0], public_usage(row)) for row in db.execute(stmt))
    return totals


def task_totals(db, task_ids):
    return _totals(db, task_ids, TaskModelUsage.task_id)


def batch_totals(db, batch_ids):
    return _totals(db, batch_ids, TaskModelUsage.batch_id)


def _tokens(response):
    """Accept only reported nonnegative integers. A complete split is an exact total."""
    try:
        body = response.json()
    except (ValueError, RecursionError, httpx.ResponseNotRead):
        return {}
    usage = body.get('usage') if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return {}

    def count(key):
        value = usage.get(key)
        return value if type(value) is int and 0 <= value <= 2**53 - 1 else None

    total = count('total_tokens')
    incoming, outgoing = count('prompt_tokens'), count('completion_tokens')
    if incoming is None or outgoing is None:
        # Prefer a complete pair, without combining fields from different formats.
        pair = count('input_tokens'), count('output_tokens')
        if None not in pair or (incoming is None and outgoing is None):
            incoming, outgoing = pair
    if total is None and incoming is not None and outgoing is not None and incoming + outgoing < 2**53:
        total = incoming + outgoing
    values = dict(total_tokens=total, input_tokens=incoming, output_tokens=outgoing)
    return {key: value for key, value in values.items() if value is not None}


def _open_day(db, day):
    if db.get_bind().dialect.name == 'sqlite':
        db.execute(sqlite_insert(DailyModelUsage).values(day=day).on_conflict_do_nothing(
            index_elements=[DailyModelUsage.day]))
    elif db.get(DailyModelUsage, day) is None:
        try:
            with db.begin_nested():
                db.add(DailyModelUsage(day=day))
        except IntegrityError:
            if db.get(DailyModelUsage, day) is None:
                raise


def _open_model(db, row, model):
    # The daily row is already locked. Carry forward a pre-upgrade balance
    # once, without attributing it to the first model used after the upgrade.
    if db.get(DailyModelBreakdown, (row.day, model)) is not None:
        return
    if row.requests and db.scalar(select(DailyModelBreakdown.day).where(
            DailyModelBreakdown.day == row.day).limit(1)) is None:
        prior = {key: getattr(row, key) for key in COUNTERS}
        db.execute(insert(DailyModelBreakdown).values(day=row.day, model='', **prior))
        if not model:
            return
    db.execute(insert(DailyModelBreakdown).values(day=row.day, model=model))


def _change(db, attempt, changes):
    tables = [(DailyModelUsage, DailyModelUsage.day == attempt.day),
              (DailyModelBreakdown, (DailyModelBreakdown.day == attempt.day) &
                                    (DailyModelBreakdown.model == attempt.model))]
    if attempt.task_id:
        tables.append((TaskModelUsage, TaskModelUsage.task_id == attempt.task_id))
    for table, condition in tables:
        values = {field: func.coalesce(getattr(table, field), 0) + delta for field, delta in changes.items()}
        db.execute(update(table).where(condition).values(**values))


def _write(operation):
    try:
        with database.SessionLocal() as db:
            return database.write_with_retry(db, lambda: operation(db))
    except SQLAlchemyError:
        # The network operation must never be repeated as part of a database retry.
        raise ModelRequestError('Could not record model usage. Check the database.', 'model') from None


def check_available(budget):
    """Fast rejection before a potentially long cooldown. The writer rechecks on admission."""
    if budget.invalid:
        raise BudgetExceeded('configuration')
    if budget.requests or budget.tokens:
        try:
            with database.SessionLocal() as db:
                reason = budget.reason(db.get(DailyModelUsage, _day()))
        except SQLAlchemyError:
            raise ModelRequestError('Could not check model usage. Check the database.', 'model') from None
        if reason:
            raise BudgetExceeded(reason)


@dataclass(frozen=True)
class Attempt:
    day: str
    task_id: str | None
    retry: bool
    model: str

    def discard(self):
        """Undo admission only if a local stop prevented entry into the HTTP client."""
        _write(lambda db: _change(db, self, dict(requests=-1, retries=-int(self.retry))))

    def record(self, response):
        # A cancelled task can still receive a billable reply. Charge its original
        # task, batch and local dispatch date, even after midnight or a manual retry.
        values = _tokens(response)
        if 'total_tokens' in values:
            values['reported_requests'] = 1
        if values:
            _write(lambda db: _change(db, self, values))


def reserve(task_id, *, retry, check_active, model=''):
    """Reserve one actual attempt before sending. All writers share the daily row."""
    budget = Budget.configured()
    if budget.invalid:
        raise BudgetExceeded('configuration')

    def claim(db):
        day = _day()
        _open_day(db, day)
        # SQLite's INSERT already reserves the writer. Other engines lock this
        # row through commit. No connection or transaction is kept during HTTP.
        row = db.scalar(select(DailyModelUsage).where(DailyModelUsage.day == day).with_for_update())
        reason = budget.reason(row)
        if reason:
            raise BudgetExceeded(reason)
        if task_id:
            status = db.scalar(select(ParseTask.status).where(ParseTask.task_id == task_id))
            if status != 'processing':
                raise TimeoutError('Parsing has stopped.')
        attempt = Attempt(day, task_id, retry, safe_model(model))
        _open_model(db, row, attempt.model)
        _change(db, attempt, dict(requests=1, retries=int(retry)))
        check_active()
        return attempt

    return _write(claim)
