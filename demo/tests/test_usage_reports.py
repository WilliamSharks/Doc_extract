"""Offline history, budget notifications, privacy, SQLite upgrade and expiry."""
import csv
from datetime import date, datetime, timedelta
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
import httpx
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError

from backend import database, model_limits, model_usage, usage_reports
from backend.database import (
    DailyModelBreakdown, DailyModelUsage, ParseBatch, ParseTask, ParseTaskMetrics, ParseTaskOwner, TaskModelUsage,
)
from backend.model_endpoint import model_http_client


TODAY = date(2032, 3, 1)
NOW = datetime(2032, 3, 1, 12)
URL = 'http://127.0.0.1:11434/private/path'


def day(ago=0):
    return (TODAY - timedelta(days=ago)).isoformat()


class UsageReportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {
            'HISTORY_FILE_DIR': str(self.root), 'A23_DAILY_REQUEST_BUDGET': '0', 'A23_DAILY_TOKEN_BUDGET': '0',
            'A23_USAGE_RETENTION_DAYS': '30', 'A23_BUDGET_WARNING_PERCENT': '80',
            'A23_MODEL_MIN_INTERVAL_MS': '0', 'A23_MODEL_MAX_RETRIES': '1',
        }))
        self.enterContext(patch.object(model_usage, '_day', return_value=day()))
        self.enterContext(patch.object(model_limits, '_gate', model_limits.RequestGate()))
        self.engine = create_engine(f"sqlite:///{self.root / 'metrics.db'}", connect_args={'check_same_thread': False})
        self.addCleanup(self.engine.dispose)
        database.initialize_schema(self.engine)
        database.SessionLocal.configure(bind=self.engine)
        self.addCleanup(database.SessionLocal.configure, bind=database.engine)
        self.api = self.enterContext(api_client(self.app))

    @staticmethod
    def attempt(model, ago=0, *, retry=False, **usage):
        with patch.object(model_usage, '_day', return_value=day(ago)):
            attempt = model_usage.reserve(None, model=model, retry=retry, check_active=lambda: None)
        if usage:
            attempt.record(httpx.Response(200, json={'usage': usage}))
        return attempt

    def test_rolling_windows_have_calendar_gaps_and_only_reported_totals(self):
        self.attempt('before', 30, total_tokens=99)
        self.attempt('alpha', 29, total_tokens=7)
        self.attempt('alpha', 7, total_tokens=11)
        self.attempt('beta', 6, total_tokens=0)
        self.attempt('alpha', 1)
        self.attempt('alpha', 1, retry=True, prompt_tokens=2, completion_tokens=3)
        self.attempt('beta', input_tokens=4)
        self.attempt('future', -1, total_tokens=1000)
        for days, expected in ((7, 5), (30, 23)):
            with self.subTest(days=days):
                report = self.api.get('/usage/history', params={'days': days}).raise_for_status().json()
                self.assertEqual(report['days'], days)
                self.assertEqual((report['start_date'], report['end_date']), (day(days - 1), day()))
                self.assertEqual([r['date'] for r in report['daily']], [day(n) for n in reversed(range(days))])
                self.assertEqual(report['daily'][-2]['date'], '2032-02-29')
                self.assertEqual(report['daily'][-7]['total_tokens'], 0)
                self.assertIsNone(report['daily'][-6]['total_tokens'])
                self.assertIsNone(report['daily'][-1]['total_tokens'])
                self.assertEqual(report['daily'][-1]['input_tokens'], 4)
                summary = report['summary']
                self.assertEqual(summary['total_tokens'], expected)
                self.assertEqual((summary['requests'], summary['retries']), (4 if days == 7 else 6, 1))
                self.assertEqual(summary['unreported_requests'], 2)
                by_model = {row['model']: row for row in report['models']}
                self.assertEqual(set(by_model), {'alpha', 'beta'})
                self.assertEqual(by_model['beta']['total_tokens'], 0)
                self.assertEqual(by_model['alpha']['total_tokens'], expected)
                self.assertEqual(by_model['alpha']['retries'], 1)

    def test_pre_upgrade_history_and_same_day_balance_stay_unattributed(self):
        with database.SessionLocal() as db:
            for ago in (0, 3):
                db.add(DailyModelUsage(day=day(ago), requests=3, retries=1, reported_requests=2, total_tokens=17))
            db.commit()
        self.attempt('new', total_tokens=5)
        self.attempt('new', total_tokens=6)
        self.attempt('', total_tokens=7)
        report = self.api.get('/usage/history').json()
        groups = {row['model']: row for row in report['models']}
        self.assertEqual(groups['new']['total_tokens'], 11)
        self.assertEqual((groups[None]['requests'], groups[None]['total_tokens']), (7, 41))
        self.assertEqual(sum(row['requests'] for row in groups.values()), report['summary']['requests'])
        self.assertEqual(report['summary']['total_tokens'], 52)
        self.assertEqual(self.api.get('/usage/today').json()['total_tokens'], 35)

    def test_transport_groups_retries_and_discards_without_trusting_response_model(self):
        with model_http_client() as client, patch.object(model_limits, '_backoff', return_value=0), \
                patch.object(httpx.HTTPTransport, 'handle_request', side_effect=[
                    httpx.ConnectError('offline'), httpx.Response(200, json={'model': 'upstream-private',
                                                                           'usage': {'total_tokens': 17}}),
                ]):
            client.post(URL, json={'model': 'mini:7b', 'messages': ['private text']})
        self.attempt('aborted', retry=True).discard()
        report = self.api.get('/usage/history').json()
        self.assertEqual(report['models'], [dict(model='mini:7b', **report['summary'])])
        self.assertEqual((report['summary']['requests'], report['summary']['retries']), (2, 1))
        self.assertEqual(report['summary']['total_tokens'], 17)

    def test_warning_boundaries_disabled_fallback_and_blocked_priority(self):
        os.environ.update(A23_DAILY_REQUEST_BUDGET='5', A23_DAILY_TOKEN_BUDGET='10')
        for _ in range(3):
            self.attempt('small', total_tokens=2)

        def daily():
            return self.api.get('/usage/today').raise_for_status().json()

        self.assertEqual(daily()['warnings'], [])
        with patch.dict(os.environ, A23_BUDGET_WARNING_PERCENT='60'):
            self.assertEqual(daily()['warnings'], ['requests', 'tokens'])
        self.attempt('small', total_tokens=2)
        self.assertFalse(daily()['blocked'])
        self.assertEqual(daily()['warnings'], ['requests', 'tokens'])
        with patch.dict(os.environ, A23_BUDGET_WARNING_PERCENT='0'):
            self.assertEqual(daily()['warnings'], [])
        for invalid in ('100', '-2', ' 60', '05', '９０', '9' * 1000):
            with patch.dict(os.environ, A23_BUDGET_WARNING_PERCENT=invalid):
                self.assertEqual(daily()['warning_percent'], 80)
        with patch.dict(os.environ, A23_DAILY_REQUEST_BUDGET='0'):
            self.assertEqual(daily()['warnings'], ['tokens'])
        self.attempt('small')
        self.assertTrue(daily()['blocked'])
        self.assertEqual(daily()['warnings'], [])
        with self.assertRaises(model_usage.BudgetExceeded):
            self.attempt('small')

    def test_private_and_unsafe_model_names_never_enter_exports(self):
        sensitive = [r'C:\private\weights.gguf', '/home/private/file', '../private', r'\\private\a', 'file:../secret',
                     'https://private.example', '=HYPERLINK(1)', '@unsafe', '+unsafe', '-unsafe', 'a\nprivate',
                     'sk-test-value', 'keyMixedInName', 'hf_123456', 'weights.safetensors', 'private/model']
        with model_http_client() as client, patch.object(httpx.HTTPTransport, 'handle_request',
                                                        side_effect=lambda *_: httpx.Response(200, json={})):
            for name in sensitive:
                client.post(URL, headers={'Authorization': 'Bearer MixedIn'},
                            json={'model': name, 'messages': ['private data']})
        self.attempt('ok-3.1', total_tokens=0)
        with database.SessionLocal() as db:
            self.assertEqual(set(db.scalars(select(DailyModelBreakdown.model))), {'', 'ok-3.1'})
            # Also sanitize names on the read side if a database was manually imported.
            db.add(DailyModelUsage(day=day(1), requests=1))
            db.add(DailyModelBreakdown(day=day(1), model='=private', requests=1))
            db.commit()
        results = {}
        for output in ('csv', 'json'):
            result = self.api.get('/usage/export', params={'days': 7, 'format': output}).raise_for_status()
            self.assertEqual(result.headers['cache-control'], 'private, no-store')
            self.assertEqual(result.headers['content-disposition'],
                             f'attachment; filename="usage-{day(6)}-{day()}.{output}"')
            self.assertEqual(result.headers['x-content-type-options'], 'nosniff')
            for value in (*sensitive, 'private', 'unsafe', 'MixedIn', 'api_key', 'file_path', 'task_id'):
                self.assertNotIn(value, result.text)
            results[output] = result
        report = results['json'].json()
        self.assertEqual(report, self.api.get('/usage/history').json())
        self.assertIsNone(report['models'][0]['model'])
        self.assertEqual(report['models'][0]['requests'], len(sensitive) + 1)
        csv_rows = list(csv.DictReader(StringIO(results['csv'].content.decode('utf-8-sig'))))
        self.assertEqual([row['scope'] for row in csv_rows], ['summary'] + ['day'] * 7 + ['model'] * 2)
        self.assertEqual(csv_rows[-2]['total_tokens'], '')
        self.assertEqual(csv_rows[-1]['total_tokens'], '0')
        self.assertEqual(csv_rows[-1]['model'], 'ok-3.1')
        self.assertEqual(csv_rows[0]['requests'], str(report['summary']['requests']))

    def test_reports_require_authentication_and_fixed_windows_and_formats(self):
        with api_client(self.app, authenticated=False) as guest:
            for url in ('/usage/export', '/usage/history'):
                self.assertEqual(guest.get(url).status_code, 401)
                for days in ('0', '6', '8', '31', '-7', 'all'):
                    self.assertEqual(self.api.get(url, params={'days': days}).status_code, 422)
        for output in ('', '../csv', 'html'):
            self.assertEqual(self.api.get('/usage/export', params={'format': output}).status_code, 422)
        empty = self.api.get('/usage/history').json()
        self.assertEqual(empty['models'], [])
        self.assertEqual(empty['summary']['requests'], 0)
        self.assertIsNone(empty['summary']['total_tokens'])

    def test_retention_protects_active_recent_and_retained_attempts_on_startup(self):
        self.attempt('expired', 30, total_tokens=12)
        self.attempt('kept', 29, total_tokens=8)
        self.attempt('current', total_tokens=9)
        old, recent = NOW - timedelta(days=31), NOW - timedelta(days=1)
        states = {'expired': 'error', 'archived': 'completed', 'waiting': 'queued', 'running': 'processing',
                  'owner': 'cancelled', 'fresh': 'error', 'late': 'timed_out', 'current': 'parsed',
                  'prior': 'error', 'boundary': 'completed'}
        with database.SessionLocal() as db:
            db.add(ParseBatch(batch_id='kept', jobs_json='[]', mode='simple', template_name=''))
            db.add(ParseBatch(batch_id='gone', jobs_json='[]', mode='removed', template_name=''))
            for key, status in states.items():
                created = recent if key == 'fresh' else old
                end = recent if key == 'late' else NOW - timedelta(days=30) if key == 'boundary' else old
                db.add(ParseTask(task_id=key, status=status, result_json='unchanged', created_at=created))
                db.add(ParseTaskMetrics(task_id=key, finished_at=end))
                db.add(TaskModelUsage(task_id=key, requests=1, batch_id={
                    'prior': 'kept', 'current': 'kept', 'archived': 'gone'}.get(key)))
            db.add(ParseTaskOwner(task_id='owner', worker_slot=0))
            db.commit()
        with patch.object(database, '_naive_utc_now', return_value=NOW), \
                patch('backend.batch_history.recover_interrupted'), api_client(self.app):
            pass
        with database.SessionLocal() as db:
            for table in (DailyModelBreakdown, DailyModelUsage):
                self.assertEqual(set(db.scalars(select(table.day))), {day(), day(29)})
            for table in (ParseTaskMetrics, TaskModelUsage):
                self.assertEqual(set(db.scalars(select(table.task_id))), set(states) - {'expired', 'archived'})
            self.assertEqual(set(db.scalars(select(ParseTask.result_json))), {'unchanged'})
            self.assertEqual(len(list(db.scalars(select(ParseTask.task_id)))), len(states))
            self.assertEqual(model_usage.today(db)['total_tokens'], 9)

    def test_pre_upgrade_metrics_in_retained_history_survive_without_a_usage_row(self):
        old = NOW - timedelta(days=91)
        jobs = [dict(task_id=key, source_id=key, filename=key + '.txt') for key in ('old1', 'old2')]
        with database.SessionLocal() as db, patch.object(database, '_naive_utc_now', return_value=NOW):
            db.add(ParseBatch(batch_id='legacy', jobs_json=json.dumps(jobs), mode='simple', template_name=''))
            for key in ('old1', 'old2', 'expired'):
                db.add(ParseTask(task_id=key, status='parsed', created_at=old))
                db.add(ParseTaskMetrics(task_id=key, finished_at=old))
            db.commit()
            self.assertEqual(usage_reports.prune(db)['parse_task_metrics'], 1)
            self.assertEqual(set(db.scalars(select(ParseTaskMetrics.task_id))), {'old1', 'old2'})
            self.assertEqual(usage_reports.prune(db)['parse_task_metrics'], 0)

    def test_retention_validation_and_deletion_rollback(self):
        for value in ('29', '3651', '0', '030', ' 35', 'x', '9' * 1000):
            with patch.dict(os.environ, A23_USAGE_RETENTION_DAYS=value):
                self.assertEqual(usage_reports.retention_days(), 90)
        self.attempt('expired', 30)
        with self.engine.begin() as conn:
            conn.exec_driver_sql("CREATE TRIGGER deny_expiry BEFORE DELETE ON daily_model_usage "
                                 "BEGIN SELECT RAISE(ABORT, 'offline'); END")
        with database.SessionLocal() as db, self.assertRaises(IntegrityError):
            usage_reports.prune(db)
        with database.SessionLocal() as db:
            self.assertIsNotNone(db.get(DailyModelBreakdown, (day(30), 'expired')))
            self.assertEqual(db.get(DailyModelUsage, day(30)).requests, 1)

    def test_existing_schema_upgrade_is_idempotent_and_preserves_counts(self):
        older = create_engine(f"sqlite:///{self.root / 'existing.db'}")
        self.addCleanup(older.dispose)
        with older.begin() as db:
            db.exec_driver_sql("CREATE TABLE task_model_usage (task_id VARCHAR PRIMARY KEY, batch_id VARCHAR, "
                               "requests BIGINT, retries BIGINT, reported_requests BIGINT, total_tokens BIGINT, "
                               "input_tokens BIGINT, output_tokens BIGINT)")
            db.exec_driver_sql("INSERT INTO task_model_usage VALUES ('old','b',4,1,2,19,NULL,NULL)")
        for _ in range(2):
            database.initialize_schema(older)
        inspector = inspect(older)
        self.assertIn('retry_of', {c['name'] for c in inspector.get_columns('task_model_usage')})
        for index in database._METRIC_INDEXES:
            self.assertIn(index.name, {i['name'] for i in inspector.get_indexes(index.table.name)})
        with older.connect() as db:
            self.assertEqual(tuple(db.execute(select(TaskModelUsage.requests, TaskModelUsage.total_tokens,
                                                     TaskModelUsage.retry_of)).one()), (4, 19, None))
