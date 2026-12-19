"""Read-only public model statistics and expiry of auxiliary counters."""
import csv
from datetime import date, timedelta
from io import StringIO
import logging

from fastapi import HTTPException
from sqlalchemy import delete, literal, or_, select
from sqlalchemy.exc import SQLAlchemyError

from backend import database, model_usage
from backend.database import (
    DailyModelBreakdown, DailyModelUsage, ParseBatch, ParseTask, ParseTaskMetrics, ParseTaskOwner, TaskModelUsage,
)


def _accumulate(total, row):
    for name, count in model_usage.public_usage(row).items():
        if count is not None:
            total[name] = (total[name] or 0) + count


def history(db, days):
    """Read both levels in one snapshot, including days before model attribution existed."""
    if days not in (7, 30):
        raise HTTPException(422, 'Choose a 7-day or 30-day usage report.')
    end = date.fromisoformat(model_usage._day())
    start = end - timedelta(days=days - 1)
    daily = {(start + timedelta(days=i)).isoformat(): model_usage.public_usage(None) for i in range(days)}
    summary = model_usage.public_usage(None)
    models = {}
    stmt = (select(DailyModelUsage, DailyModelBreakdown)
            .outerjoin(DailyModelBreakdown, DailyModelBreakdown.day == DailyModelUsage.day)
            .where(DailyModelUsage.day.in_(daily))
            .order_by(DailyModelUsage.day))
    previous = None
    for row, split in db.execute(stmt.execution_options(yield_per=128, populate_existing=True)):
        if row.day != previous:
            daily[row.day] = model_usage.public_usage(row)
            _accumulate(summary, row)
            previous = row.day
        # Older days have no breakdown. Unknown or unsafe identifiers always
        # form one group, even if an older database contains unsanitized text.
        if (split or row).requests:
            name = model_usage.safe_model(split.model) if split else ''
            _accumulate(models.setdefault(name, model_usage.public_usage(None)), split or row)
    ordered = sorted(models.items(), key=lambda pair: (-pair[1]['requests'], pair[0]))
    return dict(days=days, start_date=start.isoformat(), end_date=end.isoformat(), summary=summary,
                daily=[dict(date=day, **counts) for day, counts in daily.items()],
                models=[dict(model=name or None, **counts) for name, counts in ordered])


def csv_bytes(report):
    """Use the same numeric fields and safe labels as JSON. Null cells remain empty."""
    out = StringIO(newline='')
    fields = ('scope', 'start_date', 'end_date', 'date', 'model', 'requests', 'retries',
              'reported_requests', 'unreported_requests', 'input_tokens', 'output_tokens', 'total_tokens')
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()
    period = {key: report[key] for key in ('start_date', 'end_date')}
    writer.writerow(dict(scope='summary', **period, **report['summary']))
    for row in report['daily']:
        writer.writerow(dict(scope='day', **period, **row))
    for row in report['models']:
        writer.writerow(dict(scope='model', **period, **row))
    return out.getvalue().encode('utf-8-sig')


def retention_days():
    return model_usage.setting('A23_USAGE_RETENTION_DAYS', 90, 30, 3650)


def prune(db):
    """Delete statistics only. Current batch totals include all replaced attempts."""
    keep = retention_days()
    oldest_day = (date.fromisoformat(model_usage._day()) - timedelta(days=keep - 1)).isoformat()
    cutoff = database._naive_utc_now() - timedelta(days=keep)
    # Before per-task counters existed, a batch's ordered job list was the
    # only link to its metrics. Check it only for these older records.
    legacy_link = select(ParseBatch.batch_id).where(
        ParseBatch.mode != 'removed',
        ParseBatch.jobs_json.contains(literal('"') + ParseTask.task_id + literal('"'))).exists()
    expired = (select(ParseTask.task_id)
               .outerjoin(ParseTaskMetrics, ParseTaskMetrics.task_id == ParseTask.task_id)
               .outerjoin(TaskModelUsage, TaskModelUsage.task_id == ParseTask.task_id)
               .where(ParseTask.created_at < cutoff,
                      or_(TaskModelUsage.task_id.is_not(None), ParseTaskMetrics.task_id.is_not(None)),
                      or_(TaskModelUsage.task_id.is_not(None), ~legacy_link),
                      ParseTask.status.in_(('uploaded', 'parsed', 'completed', 'error', 'cancelled',
                                            'timed_out', 'interrupted')),
                      or_(ParseTaskMetrics.started_at.is_(None), ParseTaskMetrics.started_at < cutoff),
                      or_(ParseTaskMetrics.finished_at.is_(None), ParseTaskMetrics.finished_at < cutoff),
                      ~select(ParseTaskOwner.task_id).where(ParseTaskOwner.task_id == ParseTask.task_id).exists(),
                      ~select(ParseBatch.batch_id).where(ParseBatch.batch_id == TaskModelUsage.batch_id,
                                                         ParseBatch.mode != 'removed').exists()))

    def remove():
        counts = {}
        # Acquire the SQLite writer before checking task state. Drop metrics
        # first so a retained batch's usage link still protects both tables.
        for table, condition in (
            (DailyModelBreakdown, DailyModelBreakdown.day < oldest_day),
            (DailyModelUsage, DailyModelUsage.day < oldest_day),
            (ParseTaskMetrics, ParseTaskMetrics.task_id.in_(expired)),
            (TaskModelUsage, TaskModelUsage.task_id.in_(expired)),
        ):
            stmt = delete(table).where(condition).execution_options(synchronize_session=False)
            counts[table.__tablename__] = db.execute(stmt).rowcount
        return counts

    return database.write_with_retry(db, remove)


def maintain():
    try:
        with database.SessionLocal() as db:
            prune(db)
    except SQLAlchemyError:
        # A failed cleanup must not prevent access to existing results.
        logging.getLogger(__name__).warning('Usage cleanup deferred after a database error.')
