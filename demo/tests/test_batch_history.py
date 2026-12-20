"""Integration checks for authenticated batch recovery without a browser session."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_history, database, llm_gateway, local_config
from fastapi import HTTPException
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


class BatchHistoryTests(unittest.TestCase):
    def setUp(self):
        self.main = load_test_app()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.root), 'A23_BATCH_HISTORY_LIMIT': '100'}))
        self.enterContext(patch.object(local_config, 'CONFIG_PATH', self.root / 'settings.json'))
        self.enterContext(offline_network())
        self.client = self.enterContext(api_client(self.main.app))
        self.calls = []
        self.failed_names = {'second.txt', 'third.pdf'}
        from backend.embedded import excel_backend, docx_backend, pdf_backend
        for kind, module in [('excel', excel_backend), ('docx', docx_backend), ('pdf', pdf_backend)]:
            self.enterContext(patch.object(module, kind + '_background_parse_task', self.worker(kind)))

    def worker(self, kind):
        def run(task_id, path, engine, requirement, template):
            name = Path(path).name.split('_', 1)[1]
            config = llm_gateway.model_kwargs_from_engine(engine)
            self.calls.append((kind, name, path, requirement, config['model']))
            self.assertTrue(Path(path).is_file())
            if template:
                self.assertTrue(Path(template).is_file())
            with database.SessionLocal() as db:
                if name in self.failed_names:
                    database.update_task(db, task_id, 'error', '{"error":"private failure details"}')
                else:
                    payload = json.dumps({'mode': 'rows', 'columns': ['name'], 'rows': [{'name': name}]})
                    database.update_task(db, task_id, 'parsed', payload)
                    Path(path).unlink()
        return run

    @staticmethod
    def template(name='guide.xlsx'):
        data = BytesIO()
        book = Workbook()
        book.active.append(['name'])
        book.save(data)
        book.close()
        return name, data.getvalue()

    def submit(self, *, mixed=False, template=False, **extra):
        files = [('files', ('first.txt', b'private source')), ('files', ('second.txt', b'failed file'))]
        if mixed:
            files.append(('files', ('third.pdf', b'%PDF-1.5\n%%EOF')))
        if template:
            files.append(('template_file', self.template()))
        response = self.client.post('/llm/parse/batch', files=files, data={
            'mode': 'simple', 'user_requirement': 'private instructions', **extra,
        })
        response.raise_for_status()
        result = response.json()
        self.assertTrue(result['recoverable'])
        return result['batch_id'], [task['task_id'] for task in result['tasks']]

    def test_history_is_authenticated_ordered_and_contains_only_public_metadata(self):
        key = uuid4().hex
        batch, ids = self.submit(api_key=key, user_requirement='private instructions ' + key)
        with api_client(self.main.app, authenticated=False) as public:
            self.assertEqual(public.get('/batches').status_code, 401)
            self.assertEqual(public.get('/batches/' + batch).status_code, 401)
            self.assertEqual(public.post('/batches/' + batch + '/retry').status_code, 401)
        with api_client(self.main.app) as other:
            history = other.get('/batches?limit=1')
            self.assertEqual(history.headers['cache-control'], 'private, no-store')
            self.assertGreaterEqual(history.json()['total'], 1)
            entry = other.get('/batches/' + batch)
            self.assertEqual(history.json()['batches'], [entry.json()])
            self.assertEqual(entry.json()['mode'], 'simple')
            self.assertEqual(entry.json()['template_name'], '')
            self.assertEqual(entry.json()['usage']['requests'], 0)
            tasks = entry.json()['tasks']
            for task in tasks:
                self.assertGreaterEqual(task.pop('elapsed_seconds'), 0)
                usage = task.pop('usage')
                self.assertEqual((usage['requests'], usage['retries'], usage['total_tokens']), (0, 0, None))
            self.assertEqual(tasks, [
                {'task_id': ids[0], 'filename': 'first.txt', 'status': 'parsed', 'retryable': False},
                {'task_id': ids[1], 'filename': 'second.txt', 'status': 'error', 'retryable': True,
                 'error_category': 'unknown'},
            ])
            self.assertNotIn('private', history.text)
            self.assertNotIn(key, history.text)
            self.assertNotIn('file_path', history.text)
            self.assertEqual(other.get('/batches/unknown').status_code, 404)
            self.assertEqual(other.get('/batches?limit=101').status_code, 422)
            self.assertEqual(other.get('/batches?offset=-1').status_code, 422)
        with database.SessionLocal() as db:
            row = db.get(database.ParseBatch, batch)
            self.assertNotIn(key, row.requirement + row.jobs_json)
            self.assertNotIn('private source', row.requirement + row.jobs_json)

    def test_retry_uses_old_source_prompt_and_current_server_settings_without_duplicate_work(self):
        batch, ids = self.submit()
        url = '/batches/' + batch + '/retry'
        self.client.post('/llm/config/save', json={'provider': 'lmstudio', 'model': 'local-new',
                                                  'base_url': 'http://localhost:1234/v1'}).raise_for_status()
        self.client.post('/batch/save', json={'batch_id': batch, 'task_ids': ids, 'mode': 'rows',
                                              'columns': ['name'], 'rows': [{'name': 'obsolete'}]}).raise_for_status()
        self.failed_names.clear()
        data = {'task_ids': ids[1], 'mode': 'pro', 'file_path': '../no.txt', 'user_requirement': 'new',
                'base_url': 'http://example.invalid', 'api_key': 'different'}
        result = self.client.post(url, data=data)
        result.raise_for_status()
        self.assertEqual(result.json()['mode'], 'pro')
        self.assertEqual(result.json()['batch_id'], batch)
        self.assertEqual([job['status'] for job in result.json()['tasks']], ['parsed', 'queued'])
        current = [job['task_id'] for job in result.json()['tasks']]
        self.assertEqual(current[0], ids[0])
        self.assertNotEqual(current[1], ids[1])
        self.assertEqual(self.calls[-1], ('excel', 'second.txt', self.calls[1][2], 'private instructions', 'local-new'))
        self.assertEqual(self.client.post(url, data=data).status_code, 409)
        self.assertEqual(self.client.post(url, data={'task_ids': current[0]}).status_code, 409)
        self.assertEqual(len(self.calls), 3)
        detail = self.client.get('/batches/' + batch).json()
        self.assertEqual([t['status'] for t in detail['tasks']], ['parsed', 'parsed'])
        with database.SessionLocal() as db:
            self.assertIsNone(db.get(database.ParseBatch, batch).requirement)
        download = self.client.get('/export/excel/batch', params={'batch_id': batch, 'task_ids': ','.join(current)})
        download.raise_for_status()
        with closing(load_workbook(BytesIO(download.content), read_only=True)) as book:
            self.assertEqual(list(book.active.values), [('name',), ('first.txt',), ('second.txt',)])

    def test_mixed_retry_preserves_template_lifetime_and_handles_deleted_sources(self):
        batch, ids = self.submit(mixed=True, template=True)
        url = '/batches/' + batch
        self.assertEqual(self.client.get(url).json()['template_name'], 'guide.xlsx')
        Path(self.calls[1][2]).unlink()
        self.assertEqual([t['retryable'] for t in self.client.get(url).json()['tasks']], [False, False, True])
        response = self.client.post(url + '/retry', data={'task_ids': ','.join(ids[1:])},
                                    files={'template_file': self.template()})
        self.assertEqual(response.status_code, 409)
        self.assertIn('source file is unavailable', response.text)
        data = {'task_ids': ids[2]}
        for template in (None, {'template_file': self.template('wrong.xlsx')}):
            self.assertEqual(self.client.post(url + '/retry', data=data, files=template).status_code, 400)
        response = self.client.post(url + '/retry', data=data, files={'template_file': self.template()})
        response.raise_for_status()
        replacement = response.json()['tasks'][2]['task_id']
        self.assertNotEqual(replacement, ids[2])
        self.assertEqual(self.calls[-1][:3], self.calls[2][:3])
        self.assertEqual(self.calls[-1][0], 'pdf')
        self.failed_names.clear()
        self.client.post(url + '/retry', data={'task_ids': replacement},
                         files={'template_file': self.template()}).raise_for_status()
        self.assertFalse(list(self.root.glob('batch_template_*')))
        self.assertEqual(len(self.calls), 5)

    def test_retry_rejects_forged_slot_paths_and_invalid_or_foreign_ids(self):
        first, ids = self.submit()
        _, other = self.submit()
        url = '/batches/' + first
        for value, expected in (('', 400), ('../file', 400), (ids[1] + ',' + ids[1], 400),
                                (other[1], 409), (ids[0], 409)):
            self.assertEqual(self.client.post(url + '/retry', data={'task_ids': value}).status_code, expected)
        with database.SessionLocal() as db:
            db.get(database.ParseTask, ids[1]).file_path = self.calls[-1][2]
            db.commit()
        self.assertFalse(self.client.get(url).json()['tasks'][1]['retryable'])
        self.assertEqual(self.client.post(url + '/retry', data={'task_ids': ids[1]}).status_code, 409)
        self.assertEqual(len(self.calls), 4)

    def test_legacy_aggregates_are_read_only_and_never_supply_source_references(self):
        _, ids = self.submit()
        old = 'legacy_' + uuid4().hex
        self.client.post('/batch/save', json={'batch_id': old, 'task_ids': ids, 'user_requirement': 'sensitive',
                                              'source_file': '../path'}).raise_for_status()
        url = '/batches/' + old
        item = self.client.get(url)
        item.raise_for_status()
        self.assertFalse(item.json()['recoverable'])
        self.assertFalse(item.json()['can_remove'])
        self.assertFalse(any(task['retryable'] for task in item.json()['tasks']))
        self.assertNotIn('sensitive', item.text)
        self.assertIn(item.json(), self.client.get('/batches?limit=100').json()['batches'])
        self.assertEqual(self.client.post(url + '/retry', data={'task_ids': ids[1]}).status_code, 409)
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.assertEqual(len(self.calls), 2)

    def test_delete_only_forgets_the_index_and_preserves_sources_tasks_and_saved_results(self):
        batch, ids = self.submit()
        url = '/batches/' + batch
        self.assertTrue(self.client.get(url).json()['can_remove'])
        self.client.post('/batch/save', json={'batch_id': batch, 'task_ids': ids, 'mode': 'rows',
                                              'columns': ['name'], 'rows': [{'name': 'saved'}]}).raise_for_status()
        source = Path(self.calls[1][2])
        with api_client(self.main.app, authenticated=False) as public:
            self.assertEqual(public.delete(url).status_code, 401)
        self.assertEqual(self.client.delete(url).json(), {'batch_id': batch})
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertEqual(self.client.post(url + '/retry', data={'task_ids': ids[1]}).status_code, 404)
        self.assertNotIn(batch, [entry['batch_id'] for entry in self.client.get('/batches').json()['batches']])
        self.assertEqual(source.read_bytes(), b'failed file')
        self.assertEqual(self.client.get('/task/' + ids[0] + '/result').json()['status'], 'parsed')
        self.assertEqual(self.client.get('/task/' + ids[1] + '/result').json()['status'], 'error')
        download = self.client.get('/export/excel/batch', params={'batch_id': batch})
        download.raise_for_status()
        with closing(load_workbook(BytesIO(download.content), read_only=True)) as book:
            self.assertEqual(list(book.active.values), [('name',), ('saved',)])

    def test_invalid_legacy_references_do_not_displace_a_page_or_override_a_current_batch(self):
        first, ids = self.submit()
        second, _ = self.submit()
        before = self.client.get('/batches?limit=2').json()
        self.assertEqual([item['batch_id'] for item in before['batches']], [second, first])
        for old, references in ((first, list(reversed(ids))), (uuid4().hex, ['unknown', ids[0]]),
                                (uuid4().hex, [ids[0], ids[0]]), (uuid4().hex, [ids[0], '../outside'])):
            self.client.post('/batch/save', json={'batch_id': old, 'task_ids': references}).raise_for_status()
        self.assertEqual(self.client.get('/batches?limit=2').json(), before)
        page = self.client.get('/batches?limit=1&offset=1').json()
        self.assertEqual(page, {'total': before['total'], 'batches': before['batches'][1:]})

    def test_word_only_batches_and_processing_tasks_are_recoverable_but_cannot_be_requeued(self):
        from backend.embedded import docx_backend
        from docx import Document
        data = BytesIO()
        Document().save(data)
        files = [('files', (name, data.getvalue())) for name in ('a.docx', 'b.docx')]
        with patch.object(docx_backend, 'docx_background_parse_task') as worker:
            result = self.client.post('/llm/parse/batch', files=files).json()
            self.assertTrue(result['recoverable'])
            url = '/batches/' + result['batch_id']
            detail = self.client.get(url).json()
            self.assertEqual([job['status'] for job in detail['tasks']], ['processing', 'processing'])
            self.assertFalse(any(job['retryable'] for job in detail['tasks']))
            self.assertFalse(detail['can_remove'])
            self.assertEqual(self.client.delete(url).status_code, 409)
            late_save = self.client.post('/save', json={'task_id': detail['tasks'][0]['task_id'], 'fields': {}})
            self.assertEqual(late_save.status_code, 409)
            current = self.client.get(url).json()['tasks']
            for before, after in zip(detail['tasks'], current):
                self.assertGreaterEqual(after.pop('elapsed_seconds'), before.pop('elapsed_seconds'))
            self.assertEqual(current, detail['tasks'])
            retry = self.client.post(url + '/retry', data={'task_ids': detail['tasks'][0]['task_id']})
            self.assertEqual(retry.status_code, 409)
            self.assertEqual(worker.call_count, 2)

    def test_simultaneous_retries_claim_a_failed_slot_only_once(self):
        batch, ids = self.submit()
        barrier = Barrier(2)

        def attempt():
            with database.SessionLocal() as db:
                try:
                    with batch_history.prepare_retry(db, batch, ids[1], '', None):
                        barrier.wait(timeout=10)
                    return 200
                except HTTPException as error:
                    return error.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(attempt) for _ in range(2)]
            self.assertEqual(sorted(f.result() for f in attempts), [200, 409])
        with database.SessionLocal() as db:
            self.assertEqual(db.query(database.ParseTask).filter_by(file_path=self.calls[1][2]).count(), 2)
            replacement = db.query(database.TaskModelUsage).filter_by(retry_of=ids[1]).one()
            self.assertEqual(replacement.batch_id, batch)
            self.assertEqual(replacement.task_id, self.client.get('/batches/' + batch).json()['tasks'][1]['task_id'])

    def test_startup_recovers_a_crashed_worker_and_never_claims_a_live_peer(self):
        # Use the same isolated SQLite file in a second interpreter. An immediate
        # exit skips Python cleanup and tests actual OS lock release.
        code = '''
            from backend import batch_history, database
            from pathlib import Path
            from uuid import uuid4
            import os, sys
            root = Path(os.environ['HISTORY_FILE_DIR'])
            sources = []
            for name in ('first.txt', 'second.txt', 'third.txt'):
                task_id = uuid4().hex[:8]
                path = root / (task_id + '_' + name)
                path.write_bytes(b'private')
                sources.append((task_id, name, str(path)))
            with database.SessionLocal() as db:
                batch = batch_history.register(db, sources, 'pro', '', 'preserve this instruction')
                database.update_task(db, sources[0][0], 'parsed', '{"mode":"fields","fields":{"City":{"value":"Rome"}}}')
            assert database.start_queued_task(sources[1][0])
            print(batch, flush=True)
            sys.stdin.read(1)
            os._exit(17)
        '''
        with subprocess.Popen([sys.executable, '-B', '-W', 'default', '-c', textwrap.dedent(code)],
                              cwd=local_config.PROJECT_ROOT, stdout=subprocess.PIPE, stdin=subprocess.PIPE,
                              text=True) as child:
            try:
                batch = child.stdout.readline().strip()
                self.assertTrue(batch)
                url = '/batches/' + batch
                with api_client(self.main.app) as running:
                    current = running.get(url).json()
                    self.assertFalse(current['can_remove'])
                    self.assertEqual([t['status'] for t in current['tasks']], ['parsed', 'processing', 'queued'])
                    old_ids = [t['task_id'] for t in current['tasks']]
            finally:
                child.communicate('x', timeout=20)
        self.assertEqual(child.returncode, 17)
        with api_client(self.main.app) as restarted:
            current = restarted.get(url).json()
            self.assertTrue(current['can_remove'])
            self.assertEqual([t['status'] for t in current['tasks']], ['parsed', 'interrupted', 'interrupted'])
            self.assertTrue(current['tasks'][2]['retryable'])
            self.assertTrue(current['tasks'][1]['retryable'])
            result = restarted.get('/task/' + old_ids[1] + '/result').json()
            self.assertEqual(result['status'], 'interrupted')
            self.assertEqual(json.loads(result['details'])['code'], 'interrupted')
            self.assertNotIn('preserve this instruction', str(result))
            for kind in ('excel', 'word'):
                download = restarted.get(f'/export/{kind}/batch', params={'task_ids': ','.join(old_ids)})
                download.raise_for_status()
                summary = json.loads(download.headers['X-A23-Export-Summary'])
                self.assertEqual(summary['exported'], 1)
                self.assertEqual(summary['reasons'], {'interrupted': 2})
                self.assertEqual(summary['items'], [{'index': i, 'reason': 'interrupted'} for i in (2, 3)])
            self.assertFalse(self.calls)
            self.failed_names.clear()
            retry = restarted.post(url + '/retry', data={'task_ids': old_ids[1]})
            retry.raise_for_status()
            ids = [t['task_id'] for t in retry.json()['tasks']]
            self.assertEqual(ids[0], old_ids[0])
            self.assertNotEqual(ids[1], old_ids[1])
            self.assertEqual(ids[2], old_ids[2])
            self.assertEqual([t['status'] for t in restarted.get(url).json()['tasks']], ['parsed', 'parsed', 'interrupted'])
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.calls[0][3], 'preserve this instruction')
            self.assertEqual(restarted.post(url + '/retry', data={'task_ids': old_ids[1]}).status_code, 409)
        with database.SessionLocal() as db:
            self.assertFalse(db.query(database.ParseTaskOwner).filter(
                database.ParseTaskOwner.task_id.in_(ids + old_ids)).count())
        lock = Path(str(database.engine.url.database) + '-workers.lock')
        self.assertEqual(lock.stat().st_size, 0)

    def test_legacy_grace_period_and_active_local_owners_survive_concurrent_startup(self):
        now = database._naive_utc_now()
        old = now - timedelta(days=3)
        statuses = ['processing', 'processing', 'uploaded', 'error', 'cancelled', 'completed', 'parsed']
        ids = [uuid4().hex for _ in statuses]
        active = uuid4().hex
        with database.SessionLocal() as db:
            for i, status in enumerate(statuses):
                db.add(database.ParseTask(task_id=ids[i], status=status, created_at=now if i == 1 else old))
            db.add(database.ParseTask(task_id=active, status='uploaded', created_at=old))
            db.commit()
            database.update_task(db, active, 'processing')
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: batch_history.maintain_history(), range(2)))
        with database.SessionLocal() as db:
            self.assertEqual([db.get(database.ParseTask, item).status for item in ids], ['interrupted', *statuses[1:]])
            self.assertEqual(db.get(database.ParseTask, active).status, 'processing')
            self.assertIsNotNone(db.get(database.ParseTaskOwner, active))
            database.cancel_parse_task(db, active)
            self.assertIsNone(db.get(database.ParseTaskOwner, active))
            self.assertEqual(database.recover_interrupted(db), 0)

    def test_retention_prunes_only_older_finished_indexes_and_never_revives_saved_exports(self):
        isolated = create_engine('sqlite://')
        self.addCleanup(isolated.dispose)
        database.Base.metadata.create_all(isolated)
        source = self.root / 'untouched.txt'
        source.write_bytes(b'original')
        with Session(isolated) as db, patch.dict(os.environ, {'A23_BATCH_HISTORY_LIMIT': '1'}):
            cases = [('plain', 'completed'), ('aggregate', 'parsed'), ('newest', 'parsed'), ('failed', 'error'),
                     ('orphan', 'interrupted'), ('running', 'processing'), ('queued', 'queued'), ('uploaded', 'uploaded')]
            for order, (batch, status) in enumerate(cases):
                ids = [batch + '_a', batch + '_b']
                jobs = [dict(task_id=item, source_id=item, filename=item + '.txt') for item in ids]
                db.add(database.ParseBatch(batch_id=batch, mode='pro', jobs_json=json.dumps(jobs),
                                           created_at=database._naive_utc_now() + timedelta(minutes=order),
                                           template_name='guide.xlsx', requirement='private'))
                for i, item in enumerate(ids):
                    db.add(database.ParseTask(task_id=item, status=status if i else 'parsed', result_json='original',
                                              file_name=item + '.txt', file_path=str(source)))
                if batch == 'aggregate':
                    db.add(database.BatchResult(batch_id=batch, task_ids_json=json.dumps(ids), result_json='saved'))
            db.commit()
            self.assertEqual(batch_history.prune_history(db), 2)
            self.assertEqual(batch_history.prune_history(db), 0)
            self.assertIsNone(db.get(database.ParseBatch, 'plain'))
            marker = db.get(database.ParseBatch, 'aggregate')
            self.assertEqual((marker.requirement, marker.template_name, marker.jobs_json), (None, '', '[]'))
            self.assertEqual(db.get(database.BatchResult, 'aggregate').result_json, 'saved')
            self.assertEqual(db.query(database.ParseTask).filter_by(result_json='original').count(), len(cases) * 2)
            self.assertEqual(source.read_bytes(), b'original')
            history = batch_history.page(db, 20, 0)
            self.assertEqual(history['total'], len(cases) - 2)
            self.assertEqual([item['batch_id'] for item in history['batches']], [b for b, _ in reversed(cases[2:])])
            for batch in ('plain', 'aggregate'):
                with self.assertRaises(HTTPException) as caught:
                    batch_history.detail(db, batch)
                self.assertEqual(caught.exception.status_code, 404)
            for batch in ('running', 'queued', 'uploaded'):
                with self.assertRaises(HTTPException) as caught:
                    batch_history.remove(db, batch)
                self.assertEqual(caught.exception.status_code, 409)

    def test_transaction_failure_rolls_back_batch_and_cleans_temporary_files(self):
        batch, ids = self.submit(template=True)
        with database.SessionLocal() as db:
            count = db.query(database.ParseBatch).count()
        with patch.object(batch_history, 'insert_parse_tasks', side_effect=RuntimeError('database down')), \
                api_client(self.main.app, raise_server_exceptions=False) as client:
            response = client.post('/llm/parse/batch', files=[
                ('files', ('one.txt', b'a')), ('files', ('two.txt', b'b')), ('template_file', self.template()),
            ])
            self.assertEqual(response.status_code, 500)
            response = client.post('/batches/' + batch + '/retry', data={'task_ids': ids[1]},
                                   files={'template_file': self.template()})
            self.assertEqual(response.status_code, 500)
        with database.SessionLocal() as db:
            self.assertEqual(db.query(database.ParseBatch).count(), count)
        self.assertEqual([t['task_id'] for t in self.client.get('/batches/' + batch).json()['tasks']], ids)
        self.assertEqual(list(self.root.iterdir()), [Path(self.calls[1][2])])
        self.assertEqual(len(self.calls), 2)
