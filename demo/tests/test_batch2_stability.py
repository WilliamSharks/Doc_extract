import base64
from concurrent.futures import Future
from contextlib import redirect_stdout
from contextvars import Context
from io import StringIO
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network

import httpx
from backend import file_storage, llm_gateway, local_config
from backend.database import BatchResult, ParseTask, SessionLocal, engine, write_with_retry
from backend.learning.service import LearningService
from backend.model_endpoint import InvalidModelConfig, model_http_client
from sqlalchemy import event
from sqlalchemy.exc import OperationalError


def completion(content):
    return httpx.Response(200, json={
        'id': 'offline', 'object': 'chat.completion', 'created': 0, 'model': 'offline',
        'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': content}, 'finish_reason': 'stop'}],
    })


class StabilityTests(unittest.TestCase):
    def setUp(self):
        self.main = load_test_app()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.history = self.root / 'history'
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.history)}))
        self.enterContext(patch.object(file_storage, 'PROJECT_ROOT', self.root))
        self.enterContext(patch.object(local_config, 'CONFIG_PATH', self.root / 'settings.json'))
        self.client = self.enterContext(api_client(self.main.app))
        self.enterContext(offline_network())

    def learning_service(self):
        service = LearningService(self.root)
        self.enterContext(patch('backend.learning.router.learning_service', service))
        self.enterContext(patch('backend.unified.application.a23_learning_service', service))
        service.update_settings({'enabled': True})
        return service

    def upload_sample(self, value, **form):
        files = {'source_file': ('source.txt', '城市 北京'.encode()),
                 'target_file': ('result.json', json.dumps([{'城市': value}]).encode())}
        response = self.client.post('/learning/samples', files=files, data=form)
        response.raise_for_status()
        return response.json()

    def test_new_samples_need_explicit_approval_before_injection(self):
        service = self.learning_service()
        self.assertTrue(service.settings()['verified_only'] and service.settings()['require_evidence_review'])
        for form in ({}, {'status': 'verified'}):
            item = self.upload_sample('北京', **form)
            self.assertTrue(item['review']['complete'])
            self.assertEqual(item['status'], 'candidate')
        requirement = '提取城市'
        self.assertEqual(service.enhance_requirement(requirement, source_name='source.txt'), requirement)
        url = '/learning/samples/' + item['sample_id']
        self.assertEqual(self.client.post(url + '/status', json={}).status_code, 400)
        approved = self.client.post(url + '/status', json={'status': 'verified'}).json()
        self.assertTrue(approved['review']['completed_at'])
        self.assertIn('人工确认标准样本', service.enhance_requirement(requirement, source_name='source.txt'))
        self.client.post(url + '/enabled', json={'enabled': False}).raise_for_status()
        self.assertEqual(service.enhance_requirement(requirement, source_name='source.txt'), requirement)

    def test_incomplete_and_reopened_evidence_cannot_enter_prompts(self):
        service = self.learning_service()
        item = self.upload_sample('武汉', status='verified')
        url = '/learning/samples/' + item['sample_id']
        self.assertFalse(item['review']['complete'])
        self.assertEqual(item['status'], 'candidate')
        service.update_settings({'verified_only': False, 'require_evidence_review': False})
        self.assertEqual(self.client.post(url + '/status', json={'status': 'verified'}).status_code, 400)
        self.assertEqual(self.client.post(url + '/review/complete', json={}).status_code, 400)
        prompt = '提取城市'
        self.assertEqual(service.enhance_requirement(prompt, source_name='source.txt'), prompt)
        evidence = {'row_index': 0, 'field': '城市', 'action': 'manual_confirm', 'source_text': '已核对的武汉原文'}
        self.client.post(url + '/evidence/review', json=evidence).raise_for_status()
        approved = self.client.post(url + '/review/complete', json={}).json()
        self.assertEqual(approved['status'], 'verified')
        self.assertIn('人工确认标准样本', service.enhance_requirement(prompt, source_name='source.txt'))
        evidence['action'] = 'pending'
        self.client.post(url + '/evidence/review', json=evidence).raise_for_status()
        self.assertEqual(service.enhance_requirement(prompt, source_name='source.txt'), prompt)

    def test_legacy_auto_verified_sample_requires_reconfirmation(self):
        service = self.learning_service()
        source, target = self.root / 'source.txt', self.root / 'target.json'
        source.write_text('城市 北京', encoding='utf-8')
        target.write_text('[{"城市":"北京"}]', encoding='utf-8')
        item = service.create_sample_from_paths(source, target)
        self.assertEqual(item['status'], 'candidate')
        self.assertTrue(item['review']['complete'])
        item.update(status='verified', requested_status='verified')  # shape written by the old create route
        (service.samples_dir / (item['sample_id'] + '.json')).write_text(json.dumps(item), encoding='utf-8')
        self.assertEqual(service.match_samples(requirement='城市', source_name='source.txt'), [])
        self.assertEqual(service.get_sample(item['sample_id'])['status'], 'candidate')

    def test_successful_probe_hides_filesystem_model_and_endpoint_path(self):
        models = [str(self.root / 'weights.gguf'), r'C:\private\weights.gguf', r'\\server\models\weights.gguf', 'org/model']
        for model in models:
            seen = []
            def respond(transport, request):
                seen.append(json.loads(request.content)['model'])
                return completion('OK ' + model)
            with self.subTest(model_kind='public' if model == 'org/model' else 'path'):
                with patch.object(httpx.HTTPTransport, 'handle_request', respond):
                    response = self.client.post('/llm/test', json={
                        'provider_type': 'local', 'provider': 'ollama', 'model': model,
                        'base_url': 'http://localhost:11434/private/subdir',
                    })
                self.assertEqual(seen, [model])
                self.assertTrue(response.json()['ok'])
                self.assertEqual(response.json()['model'], model if model == 'org/model' else '')
                self.assertNotIn('/private/subdir', response.text)
                self.assertNotIn('weights.gguf', response.text)

    def test_background_model_arguments_are_request_scoped_references(self):
        from backend.embedded import excel_backend, docx_backend, pdf_backend
        cfg = {'provider': 'deepseek', 'model': 'chosen-model', 'api_key': secrets.token_urlsafe()}
        legacy = llm_gateway.LLM_CONFIG_PREFIX + base64.urlsafe_b64encode(json.dumps(cfg).encode()).decode()
        references = []
        def worker(task_id, path, engine_name, requirement, template):
            self.assertTrue(engine_name.startswith(llm_gateway.LLM_REF_PREFIX))
            self.assertTrue(len(engine_name.removeprefix(llm_gateway.LLM_REF_PREFIX)) == 32)
            self.assertFalse(cfg['api_key'] in engine_name or legacy in engine_name)
            selected = llm_gateway.model_kwargs_from_engine(engine_name)
            self.assertEqual(selected['model'], 'chosen-model')
            self.assertTrue(secrets.compare_digest(cfg['api_key'], selected['api_key']))
            references.append(engine_name)
        self.client.post('/llm/config/save', json=cfg).raise_for_status()
        cases = [(self.main.app, excel_backend, 'excel', {}),
                 (self.main.app, excel_backend, 'excel', {**cfg, 'llm_model': 'chosen-model'}),
                 (self.main.excel_app, excel_backend, 'excel', {'model': legacy}),
                 (self.main.docx_app, docx_backend, 'docx', {'model': legacy}),
                 (self.main.pdf_app, pdf_backend, 'pdf', {'model': legacy})]
        for app, module, kind, form in cases:
            with api_client(app) as client, patch.object(module, kind + '_background_parse_task', worker):
                response = client.post('/llm/parse/batch', files={'files': ('example.txt', b'sample')}, data=form)
                response.raise_for_status()
                self.assertFalse(cfg['api_key'] in response.text or legacy in response.text)
                with self.assertRaises(InvalidModelConfig):
                    llm_gateway.model_kwargs_from_engine(references[-1])
        self.assertEqual(len(set(references)), len(cases))
        response = self.client.post('/llm/parse/batch', files={'files': ('example.txt', b'sample')},
                                    data={'model': references[0]})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(references[0], response.text)

    def test_transport_timeouts_reach_sdk_langchain_table_and_probe(self):
        from backend.embedded import docx_backend, excel_backend, pdf_backend
        from backend.unified import application
        from langchain_openai import ChatOpenAI
        self.enterContext(patch.dict(os.environ, {'LLM_REQUEST_TIMEOUT': '7.5', 'LLM_TEST_TIMEOUT': '2'}))
        with model_http_client() as http:
            self.assertEqual(http.timeout.read, 7.5)
        sdk, _ = llm_gateway.build_openai_client('ollama')
        with sdk:
            self.assertEqual((sdk.timeout, sdk.max_retries), (7.5, 0))
        read_timeouts = []
        def respond(transport, request):
            read_timeouts.append(request.extensions['timeout']['read'])
            return completion('[{"city":"Sample"}]')
        self.enterContext(patch.object(httpx.HTTPTransport, 'handle_request', respond))
        path = self.root / 'source.txt'
        path.write_text('source', encoding='utf-8')
        with patch('langchain_openai.ChatOpenAI', side_effect=ChatOpenAI) as constructor:
            for analyze in (excel_backend.excel__analyze_document_with_langchain, docx_backend.docx__analyze_document_with_langchain):
                analyze(str(path), 'ollama', 'extract')
                options = constructor.call_args.kwargs
                self.assertEqual((options['timeout'], options['max_retries']), (7.5, 0))
        pdf_backend.pdf__analyze_document_with_openai_sdk(str(path), 'ollama', 'extract')
        pdf_backend.pdf_llm_json_from_prompt('ollama', 'extract')
        pdf_backend.pdf__analyze_pdf_text_chunk_with_openai_sdk('sample', 'ollama', 'extract')
        ref = llm_gateway.encode_llm_config(provider_type='local', provider='ollama', llm_model='offline')
        application._call_openai_compatible_chat('extract', 'sample', ref)
        probe = self.client.post('/llm/test', json={'provider_type': 'local', 'provider': 'ollama'})
        self.assertTrue(probe.json()['ok'])
        self.assertEqual(read_timeouts, [7.5] * 6 + [2])

    def test_chunk_deadline_cancels_queue_and_does_not_wait_for_worker(self):
        from backend import llm_controller as controller
        # This future stands for a stuck worker. Failing on an unbounded wait keeps this test deterministic.
        class Suspended(Future):
            def result(self, timeout=None):
                if timeout is None:
                    raise AssertionError('分块不能无限等待')
                waits.append(timeout)
                raise TimeoutError()
        waits = []
        pool = Mock()
        pool.submit.side_effect = lambda *args: Suspended()
        self.enterContext(patch.object(controller, 'ThreadPoolExecutor', return_value=pool))
        clock = self.enterContext(patch.object(controller, 'monotonic', return_value=100.0))
        def expire(pending, *, timeout, return_when):
            self.assertEqual(timeout, 7)
            clock.return_value += timeout
            return set(), set(pending)
        self.enterContext(patch.object(controller, 'wait', expire))
        self.enterContext(patch.object(controller, 'extract_all_text', return_value='sample'))
        self.enterContext(patch.object(controller, '_prepare_chunks', return_value=['one', 'two', 'three']))
        self.enterContext(patch.object(controller, 'PARA_USE_PROCESS_POOL', False))
        self.enterContext(patch.object(controller, 'PARA_REQUEST_WORKERS', 2))
        self.enterContext(patch.dict(os.environ, {'LLM_REQUEST_TIMEOUT': '2'}))
        with self.assertRaisesRegex(TimeoutError, 'Model request timed out for chunk 1'):
            controller.analyze_document('offline')
        self.assertEqual(waits, [0])
        self.assertEqual(pool.submit.call_count, 2)
        pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)

    def test_chunk_worker_resolves_reference_and_cleans_model_echo(self):
        from backend import llm_controller as controller
        transient = secrets.token_urlsafe()
        ref = llm_gateway.encode_llm_config(provider='deepseek', llm_model='selected', api_key=transient)
        with self.assertRaises(InvalidModelConfig):
            Context().run(llm_gateway.model_kwargs_from_engine, ref)
        path = self.root / 'chunk.txt'
        path.write_text('chunk text', encoding='utf-8')
        marker = llm_gateway.LLM_CONFIG_PREFIX + 'c3Rhbg=='
        def respond(transport, request):
            self.assertEqual(json.loads(request.content)['model'], 'selected')
            self.assertTrue(secrets.compare_digest(request.headers['Authorization'], 'Bearer ' + transient))
            return completion(json.dumps([{'城市': '北京', '附注': transient + ' ' + marker}]))
        with patch.object(httpx.HTTPTransport, 'handle_request', respond), \
                patch.object(controller, 'PARA_USE_PROCESS_POOL', False), redirect_stdout(StringIO()) as progress, \
                self.assertLogs(controller.__name__, level='DEBUG') as stages:
            result = controller.analyze_document(str(path), ref, '城市')
        self.assertEqual(progress.getvalue(), '')
        log = '\n'.join(stages.output)
        self.assertIn('chunks=1', log)
        self.assertIn('Merging and normalizing', log)
        self.assertNotRegex(log, r'[\u3400-\u9fff]')
        self.assertFalse(any(value in log for value in (str(path), transient, 'chunk text', ref)))
        self.assertIn('北京', result)
        self.assertFalse(transient in result or llm_gateway.LLM_CONFIG_PREFIX in result)

    def test_new_database_has_wal_configured_timeout_and_all_orm_tables(self):
        with engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql('PRAGMA busy_timeout').scalar_one(), 30000)
        path = self.root / 'wal-check.db'
        code = '''
from sqlalchemy import inspect
from backend.database import Base, engine
assert set(Base.metadata.tables) == {'parse_tasks', 'batch_results', 'parse_batches', 'parse_task_owners',
                                     'storage_cleanup_audit', 'parse_task_metrics', 'task_model_usage', 'daily_model_usage',
                                     'daily_model_breakdown', 'result_revisions', 'result_revision_history',
                                     'revision_finance_rules', 'duplicate_reviews', 'duplicate_decisions'}
assert set(inspect(engine).get_table_names()) == set(Base.metadata.tables)
for _ in range(2):
    with engine.connect() as connection:
        assert connection.exec_driver_sql('PRAGMA journal_mode').scalar_one() == 'wal'
        assert connection.exec_driver_sql('PRAGMA busy_timeout').scalar_one() == 125
    engine.dispose()
'''
        env = {**os.environ, 'A23_DATABASE_URL': f'sqlite:///{path}', 'A23_SQLITE_TIMEOUT': '0.125',
               'HISTORY_FILE_DIR': str(self.history)}
        subprocess.run([sys.executable, '-c', code], env=env, check=True)
        self.assertTrue(path.exists())

    def lock_holder(self):
        # One other connection holds a real write lock until the first backoff. Keep this
        # connection's test-only busy timeout short so each failed write takes at most 10 ms.
        def short_wait(connection, record, proxy):
            connection.execute('PRAGMA busy_timeout=10').close()
        event.listen(engine, 'checkout', short_wait)
        self.addCleanup(engine.dispose)
        self.addCleanup(event.remove, engine, 'checkout', short_wait)
        holder = sqlite3.connect(engine.url.database, check_same_thread=False)
        self.addCleanup(holder.close)
        return holder

    def test_transient_lock_replays_save_and_batch_upsert(self):
        task = self.client.post('/upload', files={'file': ('input.txt', b'sample')}).json()['task_id']
        batch = uuid4().hex
        holder = self.lock_holder()
        payload = {'mode': 'rows', 'columns': ['city'], 'rows': [{'city': 'first'}]}
        with patch('backend.database.time.sleep', side_effect=lambda _: holder.rollback()) as delay:
            holder.execute('BEGIN IMMEDIATE')
            self.client.post('/save', json={'task_id': task, **payload}).raise_for_status()
            holder.execute('BEGIN IMMEDIATE')
            self.client.post('/batch/save', json={'batch_id': batch, 'task_ids': [task], **payload}).raise_for_status()
        self.assertEqual(delay.call_count, 2)
        payload['rows'] = [{'city': 'revised'}]
        self.client.post('/batch/save', json={'batch_id': batch, 'task_ids': [task], **payload}).raise_for_status()
        with SessionLocal() as db:
            saved = db.get(ParseTask, task)
            self.assertEqual(saved.status, 'completed')
            self.assertEqual(json.loads(saved.result_json)['rows'], [{'city': 'first'}])
            aggregate = db.get(BatchResult, batch)
            self.assertEqual(json.loads(aggregate.result_json)['rows'], [{'city': 'revised'}])
            self.assertEqual(json.loads(aggregate.task_ids_json), [task])
        from backend.unified.application import _find_batch_id_by_task_ids
        with SessionLocal() as db:
            self.assertEqual(_find_batch_id_by_task_ids(db, [task]), batch)

    def test_write_retry_limit_and_unrelated_errors(self):
        with SessionLocal() as db, patch('backend.database.time.sleep') as delay:
            for message, expected in [('database is locked', 3), ('no such table', 1)]:
                mutate = Mock(side_effect=OperationalError(None, None, sqlite3.OperationalError(message)))
                with self.assertRaises(OperationalError):
                    write_with_retry(db, mutate)
                self.assertEqual(mutate.call_count, expected)
            self.assertEqual(delay.call_count, 2)

    def test_debug_writes_are_private_optional_and_redacted_for_each_parser(self):
        from backend.embedded import docx_backend, excel_backend, pdf_backend
        transient = secrets.token_urlsafe()
        marker = llm_gateway.LLM_CONFIG_PREFIX + 'c3Rhbg=='
        cfg = {'provider': 'deepseek', 'model': 'offline', 'api_key': transient}
        self.client.post('/llm/config/save', json=cfg).raise_for_status()
        rows = json.dumps([{'city': 'North', 'note': transient}, {'city': 'South', 'note': marker}])
        private_dir = self.root / 'debug_logs'
        for enabled in (False, True):
            with patch.dict(os.environ, {'WRITE_DEBUG_RAW': '1' if enabled else '0'}):
                for app, module, kind in [(self.main.excel_app, excel_backend, 'excel'),
                                          (self.main.docx_app, docx_backend, 'docx'),
                                          (self.main.pdf_app, pdf_backend, 'pdf')]:
                    with self.subTest(enabled=enabled, backend=kind), api_client(app) as client:
                        task = client.post('/upload', files={'file': ('sample.txt', b'North, South')}).json()['task_id']
                        with patch.object(module, kind + '_analyze_document', return_value=rows):
                            client.post('/llm/parse', data={'task_id': task, 'user_requirement': 'city'}).raise_for_status()
                        with SessionLocal() as db:
                            saved = db.get(ParseTask, task)
                            self.assertEqual(saved.status, 'parsed')
                            self.assertFalse(transient in saved.result_json or llm_gateway.LLM_CONFIG_PREFIX in saved.result_json)
                        name = task + '_raw_llm.txt'
                        self.assertFalse((self.history / name).exists())
                        self.assertEqual(client.get('/download/' + name).status_code, 404)
                        self.assertEqual(private_dir.exists(), enabled)
                        if enabled:
                            content = (private_dir / name).read_text(encoding='utf-8')
                            self.assertIn('North', content)
                            self.assertFalse(transient in content or llm_gateway.LLM_CONFIG_PREFIX in content)
                            if os.name != 'nt':
                                self.assertEqual((private_dir / name).stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.history.glob('*_raw_llm.txt')), [])

    def test_legacy_raw_file_is_hidden_from_all_history_operations(self):
        base = file_storage.history_dir()
        name = 'old_RaW_LlM.TxT'
        (base / name).write_text('old diagnostic', encoding='utf-8')
        (base / 'public.txt').write_text('visible', encoding='utf-8')
        for app in [self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app]:
            with api_client(app) as client:
                self.assertEqual(client.get('/download/' + name).status_code, 404)
                self.assertEqual(client.get('/download/public.txt').text, 'visible')
        self.assertNotIn(name, self.client.get('/test_file').text)
        self.assertEqual(self.client.delete('/test_file/' + name).status_code, 404)
        self.assertEqual(self.client.post('/test_file/delete', json={'filename': name}).status_code, 404)
        self.assertNotIn(name, self.client.delete('/test_file').text)
        self.assertFalse((base / name).exists())
        with patch.dict(os.environ, {'WRITE_DEBUG_RAW': '1', 'HISTORY_FILE_DIR': str(self.root / 'debug_logs')}):
            with self.assertLogs('backend.file_storage', level='WARNING'):
                file_storage.write_debug_raw('private', {}, 'DeepSeek')
            self.assertFalse((file_storage.history_dir() / 'private_raw_llm.txt').exists())

    def test_background_lock_retry_preserves_cancellation_and_calls_model_once(self):
        from backend.embedded import excel_backend
        holder = self.lock_holder()
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                task = self.client.post('/upload', files={'file': ('rows.txt', b'North South')}).json()['task_id']
                def analyze(*args, **kwargs):
                    holder.execute('BEGIN IMMEDIATE')
                    return '[{"city":"North"},{"city":"South"}]'
                def release(_):
                    if cancel:
                        holder.execute('UPDATE parse_tasks SET status=? WHERE task_id=?', ('cancelled', task))
                    holder.commit()
                with patch.object(excel_backend, 'excel_analyze_document', side_effect=analyze) as model:
                    with patch('backend.database.time.sleep', side_effect=release) as backoff:
                        self.client.post('/llm/parse', data={'task_id': task, 'user_requirement': 'city'}).raise_for_status()
                backoff.assert_called_once()
                model.assert_called_once()
                with SessionLocal() as db:
                    row = db.get(ParseTask, task)
                    self.assertEqual(row.status, 'cancelled' if cancel else 'parsed')
                    if cancel:
                        self.assertFalse(row.result_json)
                    else:
                        self.assertIn('South', row.result_json)

    def test_existing_batch_table_can_be_read_and_updated(self):
        path = self.root / 'legacy.db'
        conn = sqlite3.connect(path)
        try:
            conn.execute("""CREATE TABLE batch_results (
                batch_id VARCHAR(64) PRIMARY KEY, task_ids_json TEXT NOT NULL DEFAULT '[]',
                result_json TEXT NOT NULL DEFAULT '{}', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
            conn.execute("INSERT INTO batch_results (batch_id, task_ids_json) VALUES ('prior', '[1]')")
            conn.commit()
        finally:
            conn.close()
        code = '''
from backend.database import BatchResult, SessionLocal, save_batch_result
with SessionLocal() as db:
    row = db.get(BatchResult, "prior")
    assert row.task_ids_json == "[1]"
    created = row.created_at
    save_batch_result(db, "prior", "[2]", "{}")
    assert row.task_ids_json == "[2]" and row.created_at == created
'''
        env = {**os.environ, 'A23_DATABASE_URL': f'sqlite:///{path}', 'HISTORY_FILE_DIR': str(self.history)}
        subprocess.run([sys.executable, '-c', code], env=env, check=True)

    def test_legacy_error_diagnostics_are_not_served_or_rewritten(self):
        transient = secrets.token_urlsafe()
        value = json.dumps({'api_key': transient}).encode()
        legacy = llm_gateway.LLM_CONFIG_PREFIX + base64.urlsafe_b64encode(value).decode()
        task = uuid4().hex
        raw = json.dumps({'error': 'upstream: ' + transient, 'engine': legacy, 'raw_preview': transient})
        with SessionLocal() as db:
            db.add(ParseTask(task_id=task, status='error', result_json=raw))
            db.commit()
        for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
            with api_client(app) as client:
                result = client.get(f'/task/{task}/result')
                self.assertEqual(result.json()['status'], 'error')
                self.assertFalse(transient in result.text or llm_gateway.LLM_CONFIG_PREFIX in result.text)
        with SessionLocal() as db:
            self.assertTrue(db.get(ParseTask, task).result_json == raw)
