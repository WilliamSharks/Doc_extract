"""Public task status must never be a transport for stored diagnostics."""
from contextlib import redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.isolated_runtime import api_client, load_test_app, offline_network
from backend import llm_gateway
from backend.database import ParseTask, SessionLocal


class TaskResultPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())

    def test_legacy_errors_and_cancellations_are_projected_without_rewriting_records(self):
        main = load_test_app()
        clients = [self.enterContext(api_client(app)) for app in
                   (main.app, main.excel_app, main.docx_app, main.pdf_app)]
        stored = json.dumps({
            'error': r'Could not open E:\private\source.docx',
            'error_category': 'network', 'error_stage': 'private',
            'traceback': 'private', 'api_key': 'private', 'source_file': 'private.docx',
            'message': 'private', 'cancelled': False, 'rows': [{'private': 'upstream reply'}],
        })
        tasks = {status: uuid4().hex for status in ('error', 'cancelled', 'timed_out', 'interrupted')}
        with SessionLocal() as db:
            for status, key in tasks.items():
                db.add(ParseTask(task_id=key, status=status, result_json=stored))
            db.commit()
        self.addCleanup(self._remove, list(tasks.values()))
        for client in clients:
            for status, key in tasks.items():
                with self.subTest(status=status, app=client.app.title):
                    response = client.get(f'/task/{key}/result')
                    response.raise_for_status()
                    self.assertNotIn('private', response.text)
                    result = response.json()
                    self.assertEqual(result['status'], status)
                    if status == 'cancelled':
                        self.assertTrue(result['cancelled'])
                        self.assertEqual(result['message'], 'Task stopped by the user.')
                        self.assertNotIn('details', result)
                    else:
                        details = json.loads(result['details'])
                        if status == 'error':
                            self.assertEqual(details, {'error': 'Parsing failed. Check the document and model settings.',
                                                       'error_category': 'network'})
                        else:
                            self.assertEqual(details, {'code': status, 'error': result['message']})
        with SessionLocal() as db:
            for key in tasks.values():
                self.assertEqual(db.get(ParseTask, key).result_json, stored)

    @staticmethod
    def _remove(ids):
        with SessionLocal() as db:
            db.query(ParseTask).filter(ParseTask.task_id.in_(ids)).delete(synchronize_session=False)
            db.commit()

    def test_malformed_details_and_unrecognized_messages_are_never_echoed(self):
        for raw in ('private', '["private"]', '[' * 3000, 'private' * 20000,
                    '{"error":{"private":1},"error_category":["private"]}',
                    '{"error":"Model service request failed (HTTP 429). private"}'):
            response = llm_gateway.public_task_result(raw, error=True)
            self.assertNotIn('private', response)
            self.assertEqual(json.loads(response)['error'], 'Parsing failed. Check the document and model settings.')
        self.assertNotIn('private', llm_gateway.task_error_message(OSError('private'), 'private'))

    def test_read_stage_does_not_print_input_paths(self):
        from backend import llm_controller
        from backend.parser import DocumentReadError

        output = StringIO()
        with redirect_stdout(output), patch.object(llm_controller, 'extract_all_text', return_value=''), \
                self.assertLogs(llm_controller.__name__, level='DEBUG') as stages:
            with self.assertRaises(DocumentReadError):
                llm_controller.analyze_document(r'E:\private\source.docx')
        self.assertEqual(output.getvalue(), '')
        self.assertIn('Reading file', stages.output[0])
        self.assertNotIn('private', str(stages.output))

    def test_fixed_business_errors_survive_while_diagnostic_fields_are_dropped(self):
        for message in ('Model service request failed (HTTP 429).', 'Model request timed out for chunk 12.',
                        'Daily model request budget reached.', 'The Word document has no readable content.',
                        'The selected worksheet was not found in the Excel template. Select a worksheet and try again.'):
            with self.subTest(message=message):
                safe = llm_gateway.task_error_message(RuntimeError(message), 'private')
                self.assertEqual(safe, message)
                raw = json.dumps({'error': safe, 'error_stage': 'background_parse', 'raw_preview': 'private'})
                result = json.loads(llm_gateway.public_task_result(raw, error=True))
                self.assertEqual(result['error'], message)
                self.assertEqual(result['error_stage'], 'background_parse')
                self.assertNotIn('private', str(result))
        result = {'rows': [{'error': 'business value', 'message': 'business message'}]}
        self.assertEqual(json.loads(llm_gateway.public_task_result(json.dumps(result))), result)
