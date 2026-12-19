"""Paged edits, compact acknowledgements and public draft settings on an isolated service."""
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import batch_history, database, editor_settings, local_config, storage_cleanup
from backend.database import ParseTask


PREVIEW = {'X-A23-Preview': '1'}
DEFAULT_META = b'<meta name="a23-draft-policy" data-days="30" data-kib="4096">'


def change(row, field, value):
    return dict(row=row, field=field, value=value)


def item(task, version, *changes, **delta):
    return dict(task_id=task, version=version, changes=list(changes), review_delta=delta)


class PageEditingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {'HISTORY_FILE_DIR': str(self.root / 'files'),
                                                  'A23_RESULT_PAGE_SIZE': '10',
                                                  'A23_DRAFT_RETENTION_DAYS': '',
                                                  'A23_DRAFT_CAPACITY_KIB': ''}))
        engine = create_engine(f"sqlite:///{self.root / 'editor.db'}", connect_args={'check_same_thread': False})
        self.addCleanup(engine.dispose)
        database.initialize_schema(engine)
        self.factory = sessionmaker(bind=engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        self.client = self.enterContext(api_client(self.app))

    def put(self, task, **body):
        with self.factory() as db:
            db.add(ParseTask(task_id=task, status='parsed', file_name=f'{task}.xlsx',
                             result_json=json.dumps(body, ensure_ascii=False)))
            db.commit()

    def tables(self):
        rows = [dict(Amount=i, City=f'City{i}', Paid=False) for i in range(321)]
        self.put('a', mode='rows', columns=['Amount', 'City', 'Paid'], rows=rows, preview_rows=rows[:5],
                 source_document={'html': 'private evidence'},
                 trace_items=[dict(row_index=320, field='Amount', value=320, quote='source quote')])
        fields = {f'F{i}': i for i in range(300)}
        fields.update({'第三百零一': 'text', '10': {'value': 0, 'quote': 'original'}, '2': False, 'City': 'Paris'})
        self.put('b', mode='fields', fields=fields)

    def get(self, task, suffix='', *, preview=False):
        response = self.client.get(f'/task/{task}/result{suffix}', headers=PREVIEW if preview else {})
        return response.raise_for_status().json()

    def save(self, *items, status=200, preview=True):
        response = self.client.post('/results/revisions', json={'items': items}, headers=PREVIEW if preview else {})
        self.assertEqual(response.status_code, status, response.text[:400])
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        if status != 200:
            return response.json()['detail']
        return response.json()['items']

    def test_default_index_remains_a_file_and_config_changes_only_one_exact_marker(self):
        page = (local_config.PROJECT_ROOT / 'demo.html').read_bytes()
        self.assertEqual(page.count(DEFAULT_META), 1)
        custom = b'<meta name="a23-draft-policy" data-days="365" data-kib="256">'
        with api_client(self.app, authenticated=False) as guest:
            for path in ('/', '/index.html'):
                default = guest.get(path).raise_for_status()
                self.assertTrue(default.content == page)
                self.assertIn('last-modified', default.headers)
                with patch.dict(os.environ, A23_DRAFT_RETENTION_DAYS='365', A23_DRAFT_CAPACITY_KIB='256'):
                    response = guest.get(path).raise_for_status()
                self.assertTrue(response.content == page.replace(DEFAULT_META, custom, 1))
                self.assertTrue(response.headers['content-type'].startswith('text/html'))
                self.assertEqual(response.headers['cache-control'], 'private, no-store')
                self.assertNotIn(os.environ['A23_API_TOKEN'].encode(), response.content)
        self.assertTrue((local_config.PROJECT_ROOT / 'demo.html').read_bytes() == page)

    def test_policy_bounds_invalid_values_and_older_frontend(self):
        for days, kib, expected in (
            ('1', '4096', (1, 4096)), ('365', '256', (365, 256)), ('0', '257', (30, 257)),
            ('366', '4097', (30, 4096)), ('8', '255', (8, 4096)), (' 7', '0300', (30, 4096)),
            ('+2', '300.0', (30, 4096)), ('１２', '1e3', (30, 4096)), ('', '', (30, 4096)),
            ('1"><script>', '5' * 6000, (30, 4096)),
        ):
            with self.subTest(days=days), patch.dict(os.environ, A23_DRAFT_RETENTION_DAYS=days,
                                                      A23_DRAFT_CAPACITY_KIB=kib):
                self.assertEqual(editor_settings.policy_marker(),
                                 b'<meta name="a23-draft-policy" data-days="%d" data-kib="%d">' % expected)
        from backend.unified import application
        with patch.object(application, 'PROJECT_ROOT', self.root), patch.dict(
                os.environ, A23_DRAFT_RETENTION_DAYS='7', A23_DRAFT_CAPACITY_KIB='256"><script>'):
            self.assertEqual(self.client.get('/').status_code, 404)
            old = b'<head><meta name="other" data-days="30" data-kib="4096"></head>\r\n'
            path = self.root / 'demo.html'
            path.write_bytes(old)
            self.assertEqual(self.client.get('/').content, old)
            path.write_bytes(DEFAULT_META + old + DEFAULT_META)
            self.assertEqual(self.client.get('/').content, DEFAULT_META.replace(b'"30"', b'"7"') + old + DEFAULT_META)

    def test_compact_acknowledgement_keeps_reviews_on_unseen_pages_and_request_order(self):
        self.tables()
        full, = self.save(dict(task_id='a', version=0, confirmed=list(range(321)), rules_key='policy'), preview=False)
        self.assertEqual(len(full['revision']['confirmed']), 321)
        self.assertTrue(full['revision']['history'])
        page = self.get('b', '/page?offset=300&limit=10&version=0')
        self.assertEqual(page['columns'], ['第三百零一', '10', '2', 'City'])
        field_index = page['result_page']['offset'] + page['columns'].index('10')
        edits = [
            item('b', 0, change(field_index, '10', 'new'), confirmed=[301]),
            item('a', 1, change(2, 'City', 'updated'), change(320, 'Amount', 777), confirmed=[2], cleared=[89]),
        ]
        saved = self.save(*edits)
        self.assertEqual(saved, [
            dict(task_id='b', revision=dict(version=1, has_original=True, rules_key='')),
            dict(task_id='a', revision=dict(version=2, has_original=True, rules_key='policy')),
        ])
        last = self.get('a', '/page?offset=320&version=2')
        self.assertEqual(last['rows'][0]['Amount'], 777)
        self.assertEqual(last['revision']['pending'], [320])
        current = self.get('a')
        self.assertEqual(current['revision']['confirmed'], [i for i in range(320) if i != 89])
        self.assertEqual(current['preview_rows'][2]['City'], 'updated')
        self.assertEqual(current['trace_items'][0]['quote'], 'source quote')
        self.assertEqual(current['trace_items'][0]['value'], 777)
        self.assertEqual(self.get('a', '?original=true')['rows'][320]['Amount'], 320)
        self.assertEqual(self.get('b')['fields']['10'], {'value': 'new', 'quote': 'original'})
        self.assertIs(self.get('b')['fields']['2'], False)
        self.assertEqual(self.get('b', '/page?offset=300&version=1')['revision']['confirmed'], [301])

    def test_small_fields_provide_explicit_order_only_for_preview(self):
        self.put('small', fields={'Name': 'old', '40': 40, '1': 1})
        self.assertNotIn('columns', self.get('small'))
        preview = self.get('small', preview=True)
        self.assertNotIn('result_page', preview)
        self.assertEqual(preview['columns'], ['Name', '40', '1'])
        self.save(item('small', 0, change(1, '40', 41)))
        self.assertEqual(self.get('small')['fields'], {'Name': 'old', '40': 41, '1': 1})
        self.assertNotIn('columns', self.get('small'))

    def test_full_editor_gets_stored_field_order_in_both_snapshots(self):
        self.tables()
        self.save(item('b', 0, change(301, '10', 'revised')))
        for original in (False, True):
            suffix = '?original=true' if original else ''
            old = self.get('b', suffix)
            self.assertNotIn('columns', old)
            reply = self.client.get('/task/b/result' + suffix, headers={'X-A23-Preview': 'full'})
            full = reply.raise_for_status().json()
            self.assertEqual(reply.headers['cache-control'], 'private, no-store')
            self.assertEqual(full, dict(old, columns=list(old['fields'])))
            self.assertEqual(full['columns'][300:], ['第三百零一', '10', '2', 'City'])
            self.assertEqual(full['fields']['10'], {'value': 0 if original else 'revised', 'quote': 'original'})
        rows = self.client.get('/task/a/result', headers={'X-A23-Preview': 'full'}).raise_for_status().json()
        self.assertEqual(rows, self.get('a'))

    def test_extra_columns_follow_deduplicated_declared_headers_on_every_page(self):
        rows = [{'A': i} for i in range(301)]
        rows[-1] = {'extra': 0, 'B': False, 'last': 1}
        self.put('sparse', mode='rows', columns=['B', 'A', 'B'], rows=rows)
        self.put('template', mode='rows', template_headers=['B', 'A'], rows=rows)
        self.put('implicit', mode='rows', rows=rows)
        self.put('complete', mode='rows', columns=['B', 'A', 'extra', 'last'], rows=rows)
        for task in ('sparse', 'template'):
            first = self.get(task, preview=True)
            last = self.get(task, '/page?offset=300&version=0')
            with patch('backend.result_pages.sqlite3') as old_driver:
                old_driver.sqlite_version_info = (3, 37, 0)
                self.assertEqual(self.get(task, '/page?offset=300&version=0'), last)
            for page in (first, last):
                self.assertEqual(page['columns'], ['B', 'A', 'extra', 'last'])
                self.assertEqual(page['declared_column_count'], 2)
                self.assertEqual(set(page['result_page']), {'offset', 'limit', 'total', 'version'})
            self.assertNotIn('declared_column_count', self.get(task))
            exported = self.client.get(f'/export/json?task_id={task}').raise_for_status().json()
            self.assertEqual(exported['columns'], first['columns'][:first['declared_column_count']])
            self.assertNotIn('extra', exported['rows'][-1])
        for task in ('implicit', 'complete'):
            self.assertNotIn('declared_column_count', self.get(task, preview=True))

    def test_invalid_field_order_rules_and_stale_second_task_roll_back_the_batch(self):
        self.tables()
        self.save(dict(task_id='b', version=0, confirmed=[301], rules_key='existing'))
        edit = item('a', 0, change(310, 'City', 'must roll back'))
        self.save(edit, item('b', 1, change(1, '10', 'page-local index')), status=400)
        self.save(edit, item('b', 1, change(302, '10', 'wrong coordinate')), status=400)
        self.save(edit, item('b', 0, change(301, '10', 'stale')), status=409)
        bad_rules = dict(item('b', 1, confirmed=[300]), rules_key='changed')
        self.save(edit, bad_rules, status=409)
        self.assertNotIn('revision', self.get('a'))
        self.assertEqual(self.get('a')['rows'][310]['City'], 'City310')
        self.assertEqual(self.get('b')['revision']['confirmed'], [301])
        self.assertEqual(self.get('b')['fields']['10']['value'], 0)

    def test_merge_after_remote_edits_reopens_conflicts_and_preserves_unrelated_confirmation(self):
        self.tables()
        remote = item('a', 0, change(259, 'Amount', 'remote'), change(272, 'Paid', True))
        local = item('a', 0, change(259, 'Amount', 'mine'), change(272, 'City', 'local'), confirmed=[259, 272, 285])
        second = item('b', 0, change(303, 'City', 'Rome'))
        self.save(remote)
        self.save(local, second, status=409)
        plan = self.client.post('/results/revisions/plan', json={'items': [local, second]}, headers=PREVIEW)
        current, other = plan.raise_for_status().json()['items']
        self.assertEqual(current.pop('conflicts'), [dict(row=259, field='Amount', local='mine', server='remote')])
        self.assertEqual(current.pop('skipped_reviews'), 2)
        self.assertEqual(current['review_delta']['confirmed'], [285])
        self.assertEqual(current['changes'], [change(272, 'City', 'local')])
        self.assertEqual(other['version'], 0)
        self.assertNotIn('revision', self.get('b'))
        current['changes'].append(change(259, 'Amount', 'mine'))
        self.save(current, second)
        result = self.get('a', '/page?offset=250&limit=40&version=2')
        self.assertEqual(result['revision']['pending'], [259, 272])
        self.assertEqual(result['revision']['confirmed'], [285])
        self.assertIs(result['rows'][22]['Paid'], True)
        self.assertEqual(result['rows'][22]['City'], 'local')
        self.assertEqual(result['rows'][9]['Amount'], 'mine')
        self.assertEqual(self.get('b')['fields']['City'], 'Rome')

    def test_saved_last_page_is_used_by_export_and_template_without_losing_other_rows(self):
        self.tables()
        self.save(item('a', 0, change(320, 'Amount', '=1+2'), change(11, 'City', 'edited')),
                  item('b', 0, change(303, 'City', 'Rome')))
        export = self.client.get('/export/json?task_id=a').raise_for_status().json()
        self.assertEqual(len(export['rows']), 321)
        self.assertEqual(export['rows'][0]['Amount'], 0)
        self.assertEqual(export['rows'][11]['City'], 'edited')
        self.assertEqual(export['rows'][-1]['Amount'], '=1+2')
        self.assertNotIn('private evidence', str(export))
        self.assertNotIn('revision', export)
        template, stream = Workbook(), BytesIO()
        template.active.append(['Amount', 'City'])
        template.save(stream)
        template.close()
        for task in ('a', 'b'):
            response = self.client.post('/autofill', data={'task_id': task},
                                        files={'template_file': ('template.xlsx', stream.getvalue())})
            target = response.raise_for_status().json()['download_url']
            workbook = load_workbook(BytesIO(self.client.get(target).raise_for_status().content))
            self.addCleanup(workbook.close)
            sheet = workbook.active
            if task == 'a':
                self.assertEqual(sheet.max_row, 322)
                self.assertEqual(sheet['B13'].value, 'edited')
                self.assertEqual((sheet['A322'].value, sheet['A322'].data_type), ('=1+2', 's'))
            else:
                self.assertEqual(sheet['B2'].value, 'Rome')
