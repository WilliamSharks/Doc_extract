"""Defensive boundary and cleanup checks on disposable files, offline."""
import asyncio
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED

from fastapi import HTTPException

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import api_security, file_storage, template_matching
from backend.learning import service


class SecurityBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.main = load_test_app()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.history = self.root / 'history'
        self.enterContext(patch.dict(os.environ, HISTORY_FILE_DIR=str(self.history)))
        self.client = self.enterContext(api_client(self.main.app))
        self.samples = service.LearningService(self.root)
        self.enterContext(patch('backend.learning.router.learning_service', self.samples))

    def test_private_headers_and_ambiguous_credentials_on_all_apps(self):
        for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
            with self.subTest(app=app.title), api_client(app, authenticated=False) as client:
                token = ('Authorization', 'Bearer ' + os.environ['A23_API_TOKEN'])
                for headers in ([token, token], [token, ('Origin', 'null'), ('Origin', 'null')]):
                    reply = client.post('/save', content=b'{', headers=headers)
                    self.assertEqual(reply.status_code, 401)
                    self.assertIn('no-store', reply.headers['cache-control'])
                reply = client.post('/save', json=[], headers=[token])
                self.assertEqual(reply.status_code, 422)
                self.assertEqual(reply.headers['cache-control'], 'private, no-store')
                self.assertEqual(reply.headers['x-content-type-options'], 'nosniff')

    def test_limits_precede_body_parsing_but_follow_authentication(self):
        with patch.dict(os.environ, A23_MAX_JSON_BYTES='1024'):
            payload = b'{"notes":"' + b'x' * 1024 + b'"}'
            for path in ('/save', '/storage/cleanup', '/storage/vacuum', '/results/revisions', '/results/duplicates'):
                for data in (payload, iter([payload[:1000], payload[1000:]])):
                    response = self.client.post(path, content=data, headers={'Content-Type':'application/json'})
                    self.assertEqual(response.status_code, 413, path)
                    self.assertNotIn('xxx', response.text)
            with api_client(self.main.app, authenticated=False) as client:
                self.assertEqual(client.post('/results/duplicates',content=payload).status_code, 401)
            for size in ('x', '-1', '1' * 5000):
                reply = self.client.post('/save',content=b'{}',headers={'Content-Length':size})
                self.assertEqual(reply.status_code, 400)
        for value in ('', '0', '1023', '67108865', '9' * 5000):
            with patch.dict(os.environ, A23_MAX_JSON_BYTES=value):
                self.assertEqual(api_security.max_json_bytes(), 32*1024*1024)
        with patch.dict(os.environ, A23_MAX_UPLOAD_BYTES='', A23_MAX_BATCH_FILES='-9'):
            self.assertEqual(file_storage.max_upload_bytes(), 20*1024*1024)
            self.assertEqual(file_storage.max_batch_files(), 20)

    def test_chunked_multipart_overflow_closes_an_already_spooled_file(self):
        # TestClient may coalesce chunks. Feed the parser two separate messages
        # so the rejection happens after a temporary file has been allocated.
        stream = tempfile.SpooledTemporaryFile(max_size=1, dir=self.root)
        self.addCleanup(stream.close)
        head = b'--sample\r\nContent-Disposition: form-data; name="file"; filename="x.txt"\r\n\r\n'
        chunks = iter((head + b'x'*1024, b'y'*(1024*1024)))
        sent = []

        async def receive():
            return {'type':'http.request', 'body':next(chunks), 'more_body':True}

        async def send(message):
            sent.append(message)

        scope = dict(type='http', method='POST', path='/upload', query_string=b'', headers=[
            (b'authorization', ('Bearer '+os.environ['A23_API_TOKEN']).encode()),
            (b'content-type', b'multipart/form-data; boundary=sample')])
        with patch.dict(os.environ, A23_MAX_UPLOAD_BYTES='12'), \
                patch('starlette.formparsers.SpooledTemporaryFile', return_value=stream) as spool:
            asyncio.run(self.main.app(scope, receive, send))
        spool.assert_called_once()
        self.assertEqual(sent[0]['status'], 413)
        self.assertTrue(stream.closed)

    def test_legacy_cleanup_never_mutates_on_get(self):
        for app in (self.main.docx_app, self.main.excel_app):
            with api_client(app) as client:
                for path in ('/test_file/retain_success', '/test_file/cleanup_uploaded'):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 405)
                    self.assertIn('POST',response.headers['allow'])

    def test_depth_counts_containers_only_and_preserves_escapes_split_across_chunks(self):
        source = json.dumps({'string':'\\"' + '[]{}"\\' * 70 + '中文', 'nested':[]}, ensure_ascii=False).encode()
        scanner = api_security.JsonDepth()
        for byte in source:
            scanner.feed(bytes([byte]))
        self.assertEqual((scanner.depth, scanner.escape, scanner.quoted), (0,False,False))
        deep = b'['*65 + b']'*65
        api_security.JsonDepth().feed(deep[1:-1])
        for path, mime in (('/storage/vacuum','application/json'), ('/save','application/a+json'),
                           ('/results/revisions','text/plain'), ('/results/duplicates','multipart/form-data'),
                           ('/task/t/result/quality','text/plain')):
            reply = self.client.post(path,content=iter([deep[:64],deep[64:]]),headers={'Content-Type':mime})
            self.assertEqual(reply.status_code,400)
            self.assertEqual(reply.json()['detail'],'Invalid or excessively nested JSON.')
        with self.assertRaises(HTTPException):
            template_matching.parse_mapping(deep.decode())
        self.assertEqual(template_matching.parse_mapping('{"{{field}}":"text"}'), {'{{field}}':'text'})

    def test_malformed_save_and_oversized_selection_stop_before_database_writes(self):
        for app in (self.main.app, self.main.excel_app, self.main.docx_app, self.main.pdf_app):
            with api_client(app) as client:
                for body in (b'{"task_id":[]}', b'{"task_id":"xx","fields":{"x":NaN}}',
                             b'{"task_id":"xx","columns":[[]]}', b'{"task_id":"xx","rows":[1]}',
                             b'{"task_id":"xx","fields":{"x":"\\ud800"}}'):
                    result = client.post('/save', content=body, headers={'Content-Type':'application/json'})
                    self.assertEqual(result.status_code, 400)
        ids = [str(i) for i in range(1001)]
        self.assertEqual(self.client.post('/batch/save',json={'batch_id':'b','task_ids':ids}).status_code,413)
        self.assertEqual(self.client.get('/export/csv', params={'task_ids':','.join(ids)}).status_code,413)

    def test_validation_learning_and_review_do_not_echo_invalid_values(self):
        private = str(self.root / 'credential.txt')
        for response, code in (
            (self.client.get('/batches', params={'limit': private}), 422),
            (self.client.post('/learning/settings', json={'top_k':private}), 400),
            (self.client.post('/learning/samples/missing/evidence/review', json={'row_index':private}), 400),
            (self.client.post('/storage/cleanup', json={'token':{},'path':private}), 400),
            (self.client.post('/storage/vacuum', json={'path':private}), 400),
        ):
            self.assertEqual(response.status_code, code)
            self.assertNotIn('credential', response.text)
            self.assertNotIn('Traceback', response.text)
        self.assertFalse(self.samples.settings_path.exists())

    def test_history_rejects_aliases_debug_and_internal_paths_and_downloads_are_passive(self):
        self.history.mkdir()
        outside = self.root / 'other.txt'
        outside.write_text('not public')
        shared = self.history / 'shared.txt'
        # A restricted Windows volume can forbid link creation altogether.
        # Supply the two-link metadata directly and exercise every route.
        shared.touch()
        original = Path.lstat
        info = original(shared)
        self.enterContext(patch.object(Path, 'lstat', lambda path:
            SimpleNamespace(st_mode=info.st_mode, st_nlink=2) if path == shared else original(path)))
        (self.history / 'report.html').write_text('<p>text</p>')
        for name in ('shared.txt', '.a23-write-12345678', 'report.html:stream', '../other.txt'):
            with self.assertRaises(HTTPException):
                file_storage.history_path(name)
        with self.assertRaises(HTTPException):
            file_storage.stored_history_path('task_raw_llm.txt')
        with self.assertRaises(HTTPException):
            file_storage.safe_filename('bad\ud800name')
        self.assertEqual(self.client.get('/download/shared.txt').status_code,400)
        self.assertNotIn('shared.txt', self.client.get('/test_file').text)
        reply = self.client.get('/download/report.html')
        self.assertIn('attachment',reply.headers['content-disposition'])
        self.assertIn('sandbox',reply.headers['content-security-policy'])
        self.assertEqual(reply.headers['x-content-type-options'],'nosniff')
        self.client.delete('/test_file').raise_for_status()
        self.assertEqual(outside.read_text(),'not public')

    def test_office_package_limits_and_part_names_are_checked_before_storing_sources(self):
        for ext, part in (('docx','word/document.xml'),('xlsx','xl/workbook.xml')):
            for extra, status in (('../outside',415), ('/absolute',415), ('a\\b.xml',415), ('large.xml',413)):
                stream = io.BytesIO()
                with ZipFile(stream, 'w', ZIP_DEFLATED) as archive:
                    archive.writestr('[Content_Types].xml','xml')
                    archive.writestr(part,'xml')
                    archive.writestr('a-b.xml' if extra == 'a\\b.xml' else extra,
                                     'x'*2000 if status==413 else 'x')
                # The ZIP writer normalizes Windows separators. Exercise the raw
                # directory entries as received from a nonconforming producer.
                if extra == 'a\\b.xml':
                    stream = io.BytesIO(stream.getvalue().replace(b'a-b.xml', b'a\\b.xml'))
                with patch.object(file_storage,'_OFFICE_BYTES',1024):
                    reply = self.client.post('/upload',files={'file':('x.'+ext,stream.getvalue())})
                self.assertEqual(reply.status_code,status, (ext,extra))
                with patch.object(file_storage,'_OFFICE_PARTS',2), self.assertRaises(HTTPException) as error:
                    file_storage.validate_office_archive(stream, '.'+ext)
                self.assertEqual(error.exception.status_code,413)
        self.assertFalse(self.history.exists() and list(self.history.iterdir()))

    def test_reference_json_expansion_and_partial_copy_rollback(self):
        target = self.root/'data.json'
        source = self.root/'data.txt'
        source.write_text('City North')
        target.write_text('['*65+']'*65)
        with self.assertRaisesRegex(service.LearningError,'nested JSON'):
            service.extract_target_table(target)
        target.write_text('[{"City":"North"},{"Cost":"10"}]')
        with patch.object(service, '_MAX_CELLS', 3), self.assertRaisesRegex(service.LearningError,'safety limit'):
            service.extract_target_table(target)
        with patch.object(service, '_json_dump',side_effect=OSError('offline')):
            with self.assertRaises(OSError):
                self.samples.create_sample_from_paths(source,target)
        for folder in (self.samples.originals,self.samples.targets,self.samples.samples_dir):
            self.assertEqual(list(folder.iterdir()),[])

    def test_sample_deletion_requires_exact_identifier_and_ownership_of_both_files(self):
        target, source = self.root/'data.json', self.root/'data.txt'
        source.write_text('City North')
        target.write_text('[{"City":"North"}]')
        item = self.samples.create_sample_from_paths(source,target)
        sid = item['sample_id']
        public = self.client.get('/learning/samples/'+sid)
        self.assertEqual(public.status_code, 200)
        self.assertNotIn('stored_file', public.text)
        with self.assertRaises(service.LearningError):
            self.samples.delete_sample(sid + '!')
        self.samples.update_settings({'top_k':1})
        item['target_file']['stored_file'] = 'learning_data/settings.json'
        service._json_dump(self.samples.samples_dir / (sid+'.json'), item)
        with self.assertRaises(service.LearningError):
            self.samples.delete_sample(sid)
        self.assertTrue((self.root/item['source']['stored_file']).is_file())
        self.assertTrue(self.samples.settings_path.is_file())
        self.assertEqual(self.samples.settings()['top_k'],1)
