"""Offline accounting through the real HTTP client, SDK, and independent SQLite sessions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
import httpx
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from backend import database, file_storage, local_config, model_limits, model_usage
from backend.model_endpoint import ModelRequestError, model_http_client
from backend.model_usage import BudgetExceeded


URL = 'http://127.0.0.1/v1/chat/completions'


def reply(**usage):
    return httpx.Response(200, json={'usage': usage})


class ModelUsageTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.object(local_config, 'CONFIG_PATH', root / 'config.json'))
        self.enterContext(patch.dict(os.environ, {
            'HISTORY_FILE_DIR': str(root), 'A23_DAILY_REQUEST_BUDGET': '0', 'A23_DAILY_TOKEN_BUDGET': '0',
            'A23_MODEL_MAX_CONCURRENCY': '4', 'A23_MODEL_MIN_INTERVAL_MS': '0', 'A23_MODEL_MAX_RETRIES': '2',
        }))
        self.enterContext(patch.object(model_limits, '_gate', model_limits.RequestGate()))
        self.enterContext(patch.object(model_limits, '_backoff', return_value=.01))
        engine = create_engine(f"sqlite:///{root / 'usage.db'}", connect_args={'check_same_thread': False})
        self.addCleanup(engine.dispose)
        database.Base.metadata.create_all(engine)
        database.SessionLocal.configure(bind=engine)
        self.addCleanup(database.SessionLocal.configure, bind=database.engine)

    @staticmethod
    def today():
        with database.SessionLocal() as db:
            return model_usage.today(db)

    def test_reported_zero_partial_and_missing_are_distinct(self):
        for data in (reply(), reply(total_tokens=False), reply(total_tokens='3'), reply(total_tokens=-1),
                     reply(total_tokens=2.1), reply(total_tokens=2**53), httpx.Response(200, text='not JSON'),
                     httpx.Response(200, json={'usage': [5]})):
            self.assertEqual(model_usage._tokens(data), {})
        self.assertEqual(model_usage._tokens(reply(prompt_tokens=2, completion_tokens=1, total_tokens=7)),
                         {'input_tokens': 2, 'output_tokens': 1, 'total_tokens': 7})
        self.assertEqual(model_usage._tokens(reply(prompt_tokens=2, input_tokens=3, output_tokens=1)),
                         {'input_tokens': 3, 'output_tokens': 1, 'total_tokens': 4})
        self.assertNotIn('total_tokens', model_usage._tokens(reply(prompt_tokens=1, output_tokens=2)))
        self.assertNotIn('total_tokens', model_usage._tokens(reply(input_tokens=2**53 - 1, output_tokens=1)))
        with patch.object(httpx.HTTPTransport, 'handle_request', side_effect=[
                reply(prompt_tokens=9), reply(total_tokens=0), reply(input_tokens=7, output_tokens=4),
        ]), model_http_client() as client:
            client.post(URL, json={})
            partial = self.today()
            self.assertEqual((partial['input_tokens'], partial['output_tokens']), (9, None))
            self.assertIsNone(partial['total_tokens'])
            client.post(URL, json={})
            self.assertEqual(self.today()['total_tokens'], 0)
            client.post(URL, json={})
        data = self.today()
        self.assertEqual((data['requests'], data['reported_requests'], data['unreported_requests']), (3, 2, 1))
        self.assertEqual((data['total_tokens'], data['input_tokens'], data['output_tokens']), (11, 16, 4))

    def test_task_batch_and_day_keep_retries_and_failed_attempts(self):
        task_id = 'attempts'
        with database.SessionLocal() as db:
            database.insert_parse_tasks(db, [(task_id, 'first.txt', 'unused')], 'processing', batch_id='batch')
            db.commit()
        token = file_storage.current_parse.set(file_storage._ParseRun(task_id))
        self.addCleanup(file_storage.current_parse.reset, token)
        with patch.object(httpx.HTTPTransport, 'handle_request', side_effect=[
                httpx.Response(429, json={}), httpx.ReadError('offline'), reply(prompt_tokens=6, completion_tokens=3),
        ]) as send, model_http_client() as client:
            client.post(URL, json={})
        self.assertEqual(send.call_count, 3)
        with database.SessionLocal() as db:
            task = model_usage.task_totals(db, [task_id])[task_id]
            self.assertEqual(task, model_usage.batch_totals(db, ['batch'])['batch'])
            daily = model_usage.today(db)
            self.assertEqual(task, {key: daily[key] for key in task})
        self.assertEqual(task, dict(requests=3, retries=2, total_tokens=9, input_tokens=6, output_tokens=3,
                                    reported_requests=1, unreported_requests=2))

    def test_invalid_limits_fail_closed_and_zero_uses_no_cap(self):
        for key in ('A23_DAILY_REQUEST_BUDGET', 'A23_DAILY_TOKEN_BUDGET'):
            for value in ('-1', '0.5', '+2', ' 1', '01', '２', '1' * 13):
                with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                    self.assertEqual(self.today()['blocked_by'], 'configuration')
                    with self.assertRaisesRegex(BudgetExceeded, 'configuration'):
                        model_limits.send_with_limits(self.fail, replayable=True)
            with patch.dict(os.environ, {key: '9' * 12}):
                self.assertFalse(model_usage.Budget.configured().invalid)
        self.assertEqual(model_usage.Budget.configured(), model_usage.Budget(None, None))
        self.assertEqual(self.today()['requests'], 0)

    def test_request_cap_prevents_retry_and_fallback_at_all_entry_points(self):
        from backend.embedded import pdf_backend
        os.environ['A23_DAILY_REQUEST_BUDGET'] = '1'
        config = dict(provider_type='local', provider='ollama', llm_model='offline')
        with api_client(self.app) as api, redirect_stdout(StringIO()), model_http_client() as client, \
                patch.object(httpx.HTTPTransport, 'handle_request', return_value=httpx.Response(429)) as send, \
                patch.object(model_limits, '_wait') as wait:
            with self.assertRaisesRegex(BudgetExceeded, 'request budget'):
                client.post(URL, json={})
            wait.assert_not_called()
            with self.assertRaises(BudgetExceeded):
                pdf_backend.pdf_llm_json_from_prompt('ollama', 'extract')
            probe = api.post('/llm/test', json=config).raise_for_status().json()
            self.assertEqual(probe.get('error_category'), 'budget_exceeded', probe)
            edited = api.post('/table/edit/ai-adjust', json=dict(
                html='<table><tr><td>North</td></tr></table>', command='Translate all rows', llm_config=config))
            self.assertEqual(edited.status_code, 429, edited.text)
            self.assertEqual(edited.json()['error_category'], 'budget_exceeded')
            task = api.post('/upload', files={'file': ('source.txt', b'North')}).json()['task_id']
            api.post('/llm/parse', data=dict(config, task_id=task, user_requirement='city')).raise_for_status()
            result = api.get('/task/' + task + '/result').raise_for_status().json()
            self.assertEqual(result['error_category'], 'budget_exceeded', result)
            self.assertEqual(result['usage']['requests'], 0)
            self.assertEqual(send.call_count, 1)
        daily = self.today()
        self.assertEqual((daily['requests'], daily['retries'], daily['blocked_by']), (1, 0, 'requests'))
        self.assertIsNone(daily['total_tokens'])

    def test_concurrent_sqlite_writers_cannot_spend_the_same_request(self):
        os.environ['A23_DAILY_REQUEST_BUDGET'] = '3'
        start = threading.Barrier(8)

        def attempt(_):
            start.wait(timeout=5)
            try:
                model_usage.reserve(None, retry=False, check_active=lambda: None)
                return True
            except BudgetExceeded:
                return False

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(attempt, range(8))), 3)
        self.assertEqual(self.today()['requests'], 3)

    def test_token_budget_serializes_dispatch_until_previous_actual_usage_is_known(self):
        os.environ['A23_DAILY_TOKEN_BUDGET'] = '10'
        start = threading.Barrier(4)

        def submit(_):
            start.wait(timeout=5)
            try:
                client.post(URL, json={})
                return True
            except BudgetExceeded:
                return False

        with model_http_client() as client, ThreadPoolExecutor(max_workers=4) as pool, \
                patch.object(httpx.HTTPTransport, 'handle_request', side_effect=[
                    reply(), reply(total_tokens=9), reply(total_tokens=3)]) as send:
            self.assertEqual(sum(pool.map(submit, range(4))), 3)
            self.assertEqual(send.call_count, 3)
        data = self.today()
        self.assertEqual((data['total_tokens'], data['blocked_by'], data['unreported_requests']), (12, 'tokens', 1))
        with patch.dict(os.environ, A23_DAILY_TOKEN_BUDGET='12'):
            with self.assertRaisesRegex(BudgetExceeded, 'token budget'):
                model_limits.send_with_limits(self.fail, replayable=True)

    def test_late_response_after_cancel_and_midnight_stays_on_dispatch_day(self):
        task_id = 'late'
        os.environ['A23_DAILY_REQUEST_BUDGET'] = '1'
        with database.SessionLocal() as db:
            database.create_parse_tasks(db, [(task_id, 'late.txt', 'unused')], 'processing')
        with patch.object(model_usage, '_day', return_value='2030-01-01') as day:
            charge = model_usage.reserve(task_id, retry=False, check_active=lambda: None)
            with database.SessionLocal() as db:
                database.cancel_parse_task(db, task_id)
            day.return_value = '2030-01-02'
            charge.record(reply(total_tokens=7))
            with self.assertRaises(TimeoutError):
                model_usage.reserve(task_id, retry=False, check_active=lambda: None)
            self.assertFalse(self.today()['blocked'])
            self.assertEqual(self.today()['requests'], 0)
            with database.SessionLocal() as db:
                self.assertEqual(model_usage.task_totals(db, [task_id])[task_id]['total_tokens'], 7)
            day.return_value = '2030-01-01'
            self.assertEqual(self.today()['total_tokens'], 7)
            self.assertTrue(self.today()['blocked'])

    def test_database_admission_failure_never_sends_or_exposes_details_to_probe(self):
        config = dict(provider_type='local', provider='ollama', llm_model='offline')
        with api_client(self.app) as api, patch.object(httpx.HTTPTransport, 'handle_request') as send, \
                patch.object(model_usage, '_open_day', side_effect=SQLAlchemyError('private path')):
            probe = api.post('/llm/test', json=config).raise_for_status().json()
            self.assertEqual(probe, dict(ok=False, error_category='model',
                                         error='Could not record model usage. Check the database.'))
            send.assert_not_called()
        self.assertEqual(self.today()['requests'], 0)

    def test_local_stop_rolls_back_and_database_failure_does_not_repeat_http(self):
        def stopped():
            raise TimeoutError()

        with self.assertRaises(TimeoutError):
            model_usage.reserve(None, retry=True, check_active=stopped)
        with patch.object(model_limits, '_check_active', side_effect=[None, None, TimeoutError()]):
            with self.assertRaises(TimeoutError):
                model_limits.send_with_limits(self.fail, replayable=True)
        self.assertEqual(self.today()['requests'], 0)
        with model_http_client() as client, patch.object(httpx.HTTPTransport, 'handle_request',
                                                        return_value=reply(total_tokens=12)) as send:
            original = model_usage._change

            def fail_record(db, task_id, day, changes):
                if 'total_tokens' in changes:
                    raise SQLAlchemyError('private path')
                original(db, task_id, day, changes)

            with patch.object(model_usage, '_change', side_effect=fail_record), self.assertRaises(ModelRequestError) as exc:
                client.post(URL, json={})
            self.assertNotIn('private path', str(exc.exception))
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.today()['requests'], 1)
        self.assertIsNone(self.today()['total_tokens'])
