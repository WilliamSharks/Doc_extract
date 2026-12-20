"""Parse uploads are scoped to the request, even when readers fail or stop."""
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import warnings

from fastapi import UploadFile

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import database, file_storage


class ResourceCleanupTests(unittest.TestCase):
    def setUp(self):
        self.main = load_test_app()
        from backend.embedded import docx_backend, excel_backend, pdf_backend
        self.adapters = [('excel', excel_backend), ('docx', docx_backend), ('pdf', pdf_backend)]
        self.history = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.history)}))
        self.enterContext(offline_network())

    @staticmethod
    def word_file():
        from docx import Document
        stream = BytesIO()
        document = Document()
        document.add_paragraph('North')
        document.save(stream)
        return 'example.docx', stream.getvalue()

    def task(self, task_id):
        with database.SessionLocal() as db:
            return db.get(database.ParseTask, task_id)

    def test_upload_close_failure_cleans_partial_file_and_rolls_back_the_batch(self):
        original_open = Path.open

        @contextmanager
        def fail_last_close(path, mode, *args, **kwargs):
            with original_open(path, mode, *args, **kwargs) as stream:
                yield stream
            if mode == 'xb' and path.name.endswith('_last.txt'):
                raise OSError('failed to flush the last file')

        first, last = [UploadFile(BytesIO(b'content'), filename=name) for name in ('first.txt', 'last.txt')]
        template = UploadFile(BytesIO(self._xlsx()), filename='guide.xlsx')
        with patch.object(Path, 'open', fail_last_close), self.assertRaisesRegex(OSError, 'failed to flush'):
            with file_storage.store_sources([first, last], template):
                self.fail('Incomplete uploads cannot be registered.')
        self.assertEqual(list(self.history.iterdir()), [])

    def test_upload_failure_keeps_existing_and_replaced_destinations(self):
        target = self.history / 'source.txt'
        target.write_bytes(b'existing')
        upload = UploadFile(BytesIO(b'content'), filename='source.txt')
        with self.assertRaises(FileExistsError):
            file_storage.save_upload_at(upload, target)
        self.assertEqual(target.read_bytes(), b'existing')

        original_open = Path.open

        @contextmanager
        def replace_on_close(path, mode, *args, **kwargs):
            with original_open(path, mode, *args, **kwargs) as stream:
                yield stream
            if mode == 'xb':
                target.replace(path)
                raise OSError('close failed after replacement')

        destination = self.history / 'replacement.txt'
        with patch.object(Path, 'open', replace_on_close), self.assertRaisesRegex(OSError, 'close failed'):
            file_storage.save_upload_at(upload, destination)
        self.assertEqual(destination.read_bytes(), b'existing')

    def test_task_timestamp_stays_naive_utc_without_deprecation_warnings(self):
        with api_client(self.main.app) as client, warnings.catch_warnings():
            warnings.simplefilter('error', DeprecationWarning)
            before = datetime.now(timezone.utc).replace(tzinfo=None)
            result = client.post('/upload', files={'file': ('input.txt', b'data')})
            after = datetime.now(timezone.utc).replace(tzinfo=None)
            created_at = self.task(result.json()['task_id']).created_at
            self.assertIsNone(created_at.tzinfo)
            self.assertLessEqual(before, created_at)
            self.assertLessEqual(created_at, after)

    def test_all_adapters_keep_shared_template_after_failure_until_last_success(self):
        files = [('files', ('one.txt', b'North')), ('files', ('two.txt', b'South')),
                 ('template_file', self.word_file())]
        for kind, module in self.adapters:
            templates = []

            def analyze(*args, **kwargs):
                templates.append(next(self.history.glob('batch_template_*.docx')))
                if len(templates) == 1:
                    raise TimeoutError('first file failed')
                return '[{"city":"South"},{"city":"North"}]'

            with self.subTest(adapter=kind), api_client(getattr(self.main, kind + '_app')) as client, \
                 patch.object(module, kind + '_analyze_document', side_effect=analyze):
                response = client.post('/llm/parse/batch', files=files)
                response.raise_for_status()
                first, second = [self.task(t['task_id']) for t in response.json()['tasks']]
                self.assertEqual((first.status, second.status), ('error', 'parsed'))
                self.assertTrue(Path(first.file_path).exists())
                self.assertFalse(Path(second.file_path).exists())
                self.assertEqual(len(templates), 2)
                self.assertEqual(templates[0], templates[1])
                self.assertFalse(templates[0].exists())

    def test_single_template_removed_on_success_failure_and_cancellation(self):
        def cancel(db, task_id):
            database.cancel_parse_task(db, task_id)
            return True

        template = self.word_file()
        for kind, module in self.adapters:
            for status in ('parsed', 'error', 'cancelled'):
                if status == 'cancelled':
                    outcome = patch.object(module, kind + '_is_task_cancelled', side_effect=cancel)
                else:
                    outcome = patch.object(module, kind + '_analyze_document', return_value='[{"city":"North"}]',
                                           side_effect=TimeoutError('offline') if status == 'error' else None)
                with self.subTest(adapter=kind, status=status), api_client(getattr(self.main, kind + '_app')) as client, outcome:
                    task_id = client.post('/upload', files={'file': ('input.txt', b'North')}).json()['task_id']
                    response = client.post('/llm/parse', data={'task_id': task_id, 'user_requirement': 'city'},
                                           files={'template_file': template})
                    response.raise_for_status()
                    task = self.task(task_id)
                    self.assertEqual(task.status, status)
                    self.assertEqual(Path(task.file_path).exists(), status != 'parsed')
                    self.assertEqual(list(self.history.glob('template_*')), [])

    def test_database_failure_does_not_leave_a_queued_reader_or_template(self):
        from backend.embedded import excel_backend
        template = ('guide.xlsx', self._xlsx())
        with api_client(self.main.app, raise_server_exceptions=False) as client, \
             patch.object(excel_backend, 'excel_background_parse_task') as worker:
            task_id = client.post('/upload', files={'file': ('input.txt', b'North')}).json()['task_id']
            with patch.object(excel_backend, 'update_task', side_effect=RuntimeError('database unavailable')):
                single = client.post('/llm/parse', data={'task_id': task_id, 'user_requirement': 'city'},
                                     files={'template_file': template})
            with patch.object(excel_backend, 'create_parse_tasks', side_effect=RuntimeError('database unavailable')):
                batch = client.post('/llm/parse/batch', files={'files': ('other.txt', b'North'), 'template_file': template})
            self.assertEqual((single.status_code, batch.status_code), (500, 500))
            worker.assert_not_called()
            self.assertEqual(list(self.history.iterdir()), [Path(self.task(task_id).file_path)])

    def test_mixed_readers_keep_template_and_release_only_their_cache_entry(self):
        from backend.embedded import docx_backend, excel_backend, pdf_backend
        data = self._xlsx()
        files = [('files', self.word_file()), ('files', ('pdf.pdf', b'%PDF-1.4\n%%EOF')),
                 ('files', ('last.txt', b'North')), ('template_file', ('guide.xlsx', data))]
        other = self.history / 'batch_template_other.xlsx'
        other.write_bytes(b'other request')
        paths = []

        def read_template(task_id, source, engine, requirement, template):
            paths.append(Path(template))
            self.main.excel_retain_success_history_files()
            self.assertEqual(Path(template).read_bytes(), data)
            docx_backend.docx_get_cached_template_metadata(template, engine)

        with api_client(self.main.app) as client, \
             patch.dict(docx_backend.docx__TEMPLATE_CACHE, {'other': {}}, clear=True) as cache, \
             patch.object(docx_backend, 'docx_background_parse_task', read_template), \
             patch.object(pdf_backend, 'pdf_background_parse_task', read_template), \
             patch.object(excel_backend, 'excel_background_parse_task', read_template), \
             patch.object(docx_backend, 'docx_extract_template_headers_from_workbook',
                          wraps=docx_backend.docx_extract_template_headers_from_workbook) as read_headers:
            client.post('/llm/parse/batch', files=files).raise_for_status()
            self.assertEqual(len(paths), 3)
            self.assertEqual(len(set(paths)), 1)
            self.assertFalse(paths[0].exists())
            self.assertTrue(other.exists())
            read_headers.assert_called_once()
            self.assertEqual(cache, {'other': {}})

    def test_unexpected_background_exception_also_releases_template(self):
        from backend.embedded import excel_backend
        with api_client(self.main.app, raise_server_exceptions=False) as client, \
             patch.object(excel_backend, 'excel_background_parse_task', side_effect=RuntimeError('worker failed')) as worker:
            files = [('files', ('one.txt', b'North')), ('template_file', ('guide.xlsx', self._xlsx()))]
            client.post('/llm/parse/batch', files=files)
            worker.assert_called_once()
            self.assertFalse(Path(worker.call_args.args[-1]).exists())

    def test_registered_batch_sources_survive_reads_and_both_legacy_delete_routes(self):
        from backend.embedded import excel_backend
        files = [('files', ('one.txt', b'North')), ('files', ('two.txt', b'South'))]
        with api_client(self.main.app) as client, patch.object(
                excel_backend, 'excel_analyze_document', return_value='[{"city":"North"}]'):
            batch = client.post('/llm/parse/batch', files=files).json()
            for entry in batch['tasks']:
                task_id = entry['task_id']
                source = Path(self.task(task_id).file_path)
                self.assertEqual(client.get(f'/task/{task_id}/result').json()['status'], 'parsed')
                self.assertEqual(client.delete('/test_file/' + source.name).status_code, 409)
                self.assertEqual(client.post('/test_file/delete', json={'name': source.name}).status_code, 409)
                self.assertTrue(source.is_file())
            self.assertEqual(client.post('/test_file/clear').json()['deleted'], 0)
            self.assertEqual(client.post('/test_file/delete', json={}).status_code, 400)
            self.assertEqual(client.get('/storage/preview').json()['usage']['uploads']['count'], 2)

    def test_learning_temp_files_are_private_counted_and_released_even_on_failure(self):
        from backend.learning.router import learning_service
        from backend import storage_cleanup

        snapshots = []

        def read_sample(source, target, **kwargs):
            for path in (source, target):
                os.utime(path, (1_000_000, 1_000_000))
            with database.SessionLocal() as db:
                snapshots.append(storage_cleanup.preview(db))
            raise ValueError('sample failure')

        files = {'source_file': ('source.txt', b'North'), 'target_file': ('target.csv', b'City,North')}
        with api_client(self.main.app) as client, patch.object(
                learning_service, 'create_sample_from_paths', side_effect=read_sample) as reader:
            response = client.post('/learning/samples', files=files)
            reader.assert_called_once()
            for path in reader.call_args.args:
                self.assertEqual(path.parent, self.history / '.a23-temp')
            self.assertEqual(len(snapshots), 1)
            self.assertEqual(snapshots[0]['usage']['temporary']['count'], 2)
            self.assertEqual(snapshots[0]['candidates'], [])
            self.assertEqual(response.status_code, 500)
            self.assertEqual(client.get('/storage/preview').json()['usage']['temporary']['count'], 0)
            self.assertEqual(client.get('/test_file').json()['count'], 0)

    @staticmethod
    def _xlsx():
        from openpyxl import Workbook
        data = BytesIO()
        workbook = Workbook()
        workbook.active.append(['City', 'Amount'])
        workbook.save(data)
        workbook.close()
        return data.getvalue()
