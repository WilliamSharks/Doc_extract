"""Durable model attempt counts and reported token usage, without request content."""
from dataclasses import dataclass
from datetime import date
import os
import re

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from backend import database
from backend.database import DailyModelUsage, ParseTask, TaskModelUsage
from backend.model_endpoint import ModelRequestError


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


def _public(row):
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
    return dict(_public(row), date=day, request_limit=budget.requests, token_limit=budget.tokens,
                blocked=bool(reason), blocked_by=reason)


def _totals(db, ids, key):
    values = list(set(ids))
    counters = ('requests', 'retries', 'reported_requests', 'total_tokens', 'input_tokens', 'output_tokens')
    fields = [func.sum(getattr(TaskModelUsage, name)).label(name) for name in counters]
    totals = {}
    for i in range(0, len(values), 500):
        stmt = select(key, *fields).where(key.in_(values[i:i + 500])).group_by(key)
        totals.update((row[0], _public(row)) for row in db.execute(stmt))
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


def _change(db, task_id, day, changes):
    for table, condition in [(DailyModelUsage, DailyModelUsage.day == day),
                             (TaskModelUsage, TaskModelUsage.task_id == task_id)]:
        if table is TaskModelUsage and not task_id:
            continue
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

    def discard(self):
        """Undo admission only if a local stop prevented entry into the HTTP client."""
        _write(lambda db: _change(db, self.task_id, self.day, dict(requests=-1, retries=-int(self.retry))))

    def record(self, response):
        # A cancelled task can still receive a billable reply. Charge its original
        # task, batch and local dispatch date, even after midnight or a manual retry.
        values = _tokens(response)
        if 'total_tokens' in values:
            values['reported_requests'] = 1
        if values:
            _write(lambda db: _change(db, self.task_id, self.day, values))


def reserve(task_id, *, retry, check_active):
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
        _change(db, task_id, day, dict(requests=1, retries=int(retry)))
        check_active()
        return Attempt(day, task_id, retry)

    return _write(claim)
