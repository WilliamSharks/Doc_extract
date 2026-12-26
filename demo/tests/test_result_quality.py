"""Offline, versioned checks for the server-side review queue."""
import asyncio
import csv
from datetime import date
import errno
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import (batch_history, database, finance, result_exports, result_pages, result_quality,
                     result_revisions, revision_history, storage_cleanup)
from backend.database import ParseTask, ResultRevision


class ReviewDay(date):
    @classmethod
    def today(cls):
        return cls(2026, 7, 7)


class ResultQualityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.app = load_test_app().app
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, A23_QUALITY_PAGE_SIZE='10', HISTORY_FILE_DIR=str(root / 'files')))
        self.engine = create_engine(f'sqlite:///{root / "quality.db"}', connect_args={'check_same_thread': False})
        self.addCleanup(self.engine.dispose)
        database.initialize_schema(self.engine)
        self.factory = sessionmaker(bind=self.engine)
        for module in (database, batch_history, storage_cleanup):
            self.enterContext(patch.object(module, 'SessionLocal', self.factory))
        self.client = self.enterContext(api_client(self.app))

    def put(self, data, task='sample', status='parsed'):
        with self.factory() as db:
            db.add(ParseTask(task_id=task, file_name='private.xlsx', status=status,
                             result_json=data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)))
            db.commit()

    def check(self, task='sample', status=200, **changes):
        response = self.client.post(f'/task/{task}/result/quality', json={'version': 0, **changes})
        self.assertEqual(response.status_code, status, response.text[:300])
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        return response.json()

    def revise(self, version=0, **edit):
        item = dict(task_id='sample', version=version, **edit)
        self.client.post('/results/revisions', json={'items': [item]}).raise_for_status()

    def test_types_normalization_and_issues_follow_editor_order(self):
        good = {'姓名': ' Ａlice ', '金额（元）': '(￥1,234.50)', 'Order Date': '2024-02-29T23:59:02.123Z',
                'Qty': '−.50%', '来源文件': 'private'}
        rows = [good, None, {'姓名': '', '金额（元）': '$1,10', 'Order Date': '2023年2月29日', 'Qty': '1e400'},
                {**good, '姓名': 'Alice', '来源文件': 'different'},
                {'姓名': 0, '金额（元）': '人民币 0.1万元', 'Order Date': '20240229', 'Qty': 0},
                {'姓名': False, '金额（元）': '+USD 1e2', 'Order Date': '2024/2/1 9:30+0800', 'Qty': '5,000'}]
        self.put(dict(mode='rows', rows=rows))
        reply = self.check()
        self.assertEqual((reply['pending'], reply['confirmed'], reply['total']), (3, 0, 3))
        self.assertFalse(reply['rules_changed'])
        result = reply['rows']
        self.assertEqual([item['row'] for item in result], [1, 2, 3])
        self.assertEqual(result[0]['issues'], [dict(column='', code='empty')])
        self.assertEqual([issue['code'] for issue in result[1]['issues']], ['missing', 'amount', 'date', 'number'])
        self.assertEqual(result[2]['issues'], [dict(column='', code='duplicate', matchRow=0)])
        for code in ('missing', 'amount', 'date', 'number'):
            with self.subTest(code=code):
                self.assertEqual(self.check(code=code)['rows'], [result[1]])

    def test_streams_once_for_cross_page_duplicates_and_keeps_only_issue_metadata(self):
        rows = [{'Name': f'private {i}', 'Amount': i} for i in range(1200)]
        for i in (801, 904, 1199):
            rows[i] = {'Amount': {'value': 50, 'quote': 'private quote'}, 'Name': 'private 50'}
        self.put(dict(mode='rows', rows=rows, trace_items=[{'quote': 'private'}],
                      source_document={'html': 'private ' * 200000}))
        with patch.object(result_revisions, 'load_result', side_effect=AssertionError('Full read')), \
             patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as streamed:
            result = self.check(offset=1, limit=1, code='duplicate')
            streamed.assert_called_once()
        self.assertEqual(result['pending'], 3)
        self.assertEqual(result['total'], 3)
        self.assertEqual(result['rows'], [dict(row=904, confirmed=False, issues=[dict(code='duplicate', column='', matchRow=50)])])
        self.assertNotIn('private', json.dumps(result))
        draft = self.check(changes=[dict(row=50, field='Name', value='new')], code='duplicate')
        self.assertEqual([entry['row'] for entry in draft['rows']], [904, 1199])
        self.assertEqual(draft['rows'][0]['issues'][0]['matchRow'], 801)
        self.assertEqual(self.check(offset=99)['rows'], [])
        with self.factory() as db:
            self.assertEqual(db.query(ResultRevision).count(), 0)
            self.assertEqual(json.loads(db.query(ParseTask).one().result_json)['rows'][50], rows[50])

    def test_unsaved_edits_reopen_decisions_but_only_explicit_reviews_approve_or_clear(self):
        self.put(dict(mode='rows', rows=[{'Name': str(i), 'Price': i} for i in range(6)]))
        self.revise(confirmed=[0, 3], pending=[1], rules_key='original')
        self.check(status=409)
        edit = dict(version=1, rules_key='original',
                    changes=[dict(row=0, field='Price', value='bad'), dict(row=2, field='Name', value='new'),
                             dict(row=3, field='Price', value=3), dict(row=4, field='Price', value='updated')],
                    review_delta=dict(confirmed=[2], cleared=[1]))
        result = self.check(**edit)
        self.assertEqual((result['pending'], result['confirmed']), (2, 2))
        self.assertFalse(result['rules_changed'])
        manual = self.check(**edit, code='manual')
        self.assertEqual([entry['row'] for entry in manual['rows']], [2, 3])
        self.assertTrue(all(entry['confirmed'] for entry in manual['rows']))
        self.assertEqual(self.check(**edit, code='manual', pending_only=True)['total'], 0)
        issues = self.check(**edit, pending_only=True, limit=1)
        self.assertEqual((issues['total'], issues['confirmed'], issues['pending']), (2, 2, 2))
        self.assertEqual(issues['rows'][0]['row'], 0)
        old = self.check(version=1, rules_key='original')
        self.assertEqual((old['pending'], old['confirmed']), (1, 2))
        changed = self.check(version=1, rules_key='new', review_delta={'confirmed': [2]})
        self.assertTrue(changed['rules_changed'])
        self.assertEqual((changed['pending'], changed['confirmed']), (4, 0))

    def test_field_order_date_overrides_sums_and_absent_required_fields(self):
        fields = {'10': {'value': '1', 'quote': 'private'}, '2': '2', 'Total': '9', 'Date': '29/02/2024', 'Amount': ''}
        self.put({'fields': fields})
        rules = [dict(type='sum', column='Total', parts=['10', '2']),
                 dict(type='date', column='Date', format='DD/MM/YYYY'), dict(type='required', column='Missing')]
        result = self.check(rules=rules, rules_key='new')
        self.assertFalse(result['rules_changed'])
        self.assertEqual([row['row'] for row in result['rows']], [0, 2, 4])
        issue = result['rows'][0]['issues'][0]
        self.assertEqual((issue['code'], issue['column']), ('business', 'Missing'))
        self.assertTrue(issue['zh'] and issue['en'])
        self.assertNotIn('private', json.dumps(result))
        self.check(status=400, changes=[dict(row=0, field='2', value='8')])
        edited = self.check(rules=rules, code='business', changes=[dict(row=1, field='2', value='8')])
        self.assertEqual([row['row'] for row in edited['rows']], [0])
        self.assertEqual(self.check(code='date')['rows'][0]['row'], 3)

    def test_instalment_schedule_golden_messages_and_edited_due_balance(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        columns = ['Contract', 'Currency', 'Paid', 'Total', 'Planned Amount', 'Due Date', 'Payment Status']
        rows = [dict(zip(columns, entry[:7], strict=True)) for entry in cases['schedule']]
        self.put(dict(mode='rows', columns=columns, rows=rows))
        rule = dict(type='installments', column='Total', contract='Contract', payment='Paid', as_of='2026-06-30')
        expected = [(i, cases['messages'][r[-1]]) for i, r in enumerate(cases['schedule']) if r[-1]]
        for offset in range(0, len(expected), 5):
            page = self.check(code='business', rules=[rule], limit=5, offset=offset)
            self.assertEqual(page['total'], len(expected))
            self.assertEqual([(r['row'], [x['zh'], x['en']]) for r in page['rows']
                              for x in r['issues'] if x['code'] == 'business'], expected[offset:offset+5])
        changes = [dict(row=2, field='Due Date', value='2026-06-30'),
                   dict(row=3, field='Paid', value='0.1'), dict(row=3, field='Payment Status', value='paid')]
        page = self.check(code='business', rules=[rule], changes=changes)
        self.assertEqual([x['row'] for x in page['rows'][:2]], [2, 4])
        self.assertEqual(self.check(code='missing', rules=[rule])['total'], 0)

    def test_grace_schedule_messages_and_thresholds_across_leap_day(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        columns = ['Contract', 'Currency', 'Paid', 'Total', 'Planned', 'Due', 'Status']
        rows = [dict(zip(columns, entry[:7], strict=True)) for entry in cases['grace_schedule']]
        self.put(dict(mode='rows', columns=columns, rows=rows))
        rule = dict(type='installments', column='Total', contract='Contract', payment='Paid',
                    as_of='2028-03-01', grace_days=2)
        expected = [(i, cases['messages'][r[-1]]) for i, r in enumerate(cases['grace_schedule']) if r[-1]]
        for offset in range(0, len(expected), 3):
            page = self.check(code='business', rules=[rule], limit=3, offset=offset)
            self.assertEqual(page['total'], len(expected))
            self.assertEqual([(r['row'], [x['zh'], x['en']]) for r in page['rows']
                              for x in r['issues'] if x['code'] == 'business'], expected[offset:offset+3])
        edited = self.check(code='business', rules=[rule], changes=[dict(row=0, field='Due', value='2028-02-28')])
        self.assertEqual(edited['rows'][0]['row'], 0)
        self.assertEqual(edited['rows'][0]['issues'][0]['zh'], cases['messages']['grace'][0])
        self.check(status=400, rules=[dict(rule, grace_days=366)])
        tax = dict(type='tax', column='Tax', base='Base', rate='Rate', precision={'USD': 5})
        self.check(status=400, rules=[tax])

    def test_business_days_and_fifo_golden_pages_and_partial_prepayment_overlay(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        columns = ['ID', 'CCY', 'Paid', 'Total', 'Planned', 'Due', 'Status']
        common = dict(type='installments', column='Total', contract='ID', payment='Paid',
                      as_of='2026-07-07', grace_mode='business', grace_days=2, holidays=['2026-07-06'])
        fifo = dict(common, allocation='fifo', planned='Planned', due='Due')
        for key, rule in (('business_schedule', common), ('fifo_schedule', fifo)):
            rows = [dict(zip(columns, entry[:7], strict=True)) for entry in cases[key]]
            self.put(dict(mode='rows', columns=columns, rows=rows), task=key)
            expected = [(i, cases['messages'][r[-1]]) for i, r in enumerate(cases[key]) if r[-1]]
            for offset in range(0, len(expected), 3):
                page = self.check(task=key, code='business', rules=[rule], limit=3, offset=offset)
                self.assertEqual(page['total'], len(expected))
                self.assertEqual([(r['row'], [x['zh'], x['en']]) for r in page['rows']
                                  for x in r['issues'] if x['code'] == 'business'], expected[offset:offset+3])
        query = dict(task='fifo_schedule', code='business', limit=100)
        edited = self.check(**query, rules=[fifo], changes=[dict(row=4, field='Paid', value=120)])
        self.assertEqual([r['row'] for r in edited['rows']], [i for i, _ in expected if i != 2])
        self.assertEqual(self.check(**query, rules=[fifo])['total'], len(expected))
        lower = self.check(**query, rules=[fifo], changes=[dict(row=4, field='Paid', value=50)])
        third, = [r for r in lower['rows'] if r['row'] == 3]
        self.assertEqual(third['issues'][0]['en'], cases['messages']['schedule'][1])
        close = self.check(**query, rules=[dict(fifo, tolerance=0.0001)])
        self.assertEqual([r['row'] for r in close['rows']], [i for i, _ in expected if i != 29])
        self.check(status=400, **query, rules=[dict(fifo, holidays=['2026-02-29'])])
        with patch('backend.quality_rules._MAX_FIFO_PLANS', 2):
            error = self.check(status=413, **query, rules=[dict(fifo, grace_days=1)])
            self.assertIn('Too many planned installments', error['detail'])
        self.assertEqual(self.check(**query, rules=[dict(fifo, grace_days=1)])['total'], len(expected) + 1)
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_dated_ledger_golden_pages_include_current_refunds_and_ignore_future_transactions(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        columns = ['ID', 'CCY', 'Paid', 'Total', 'Planned', 'Due', 'Status', 'Date', 'Refund']
        entries = cases['dated_schedule']
        rows = [dict(zip(columns, entry[:-1], strict=True)) for entry in entries]
        self.put(dict(mode='rows', columns=columns, rows=rows))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid',
                    as_of='2026-07-07', grace_mode='business', grace_days=2,
                    holidays=['2026-07-06'], workdays=['2026-07-04'], allocation='fifo',
                    planned='Planned', due='Due', payment_date='Date', refund='Refund')
        expected = [(i, cases['messages'][r[-1]]) for i, r in enumerate(entries) if r[-1]]
        for offset in range(0, len(expected), 4):
            page = self.check(code='business', rules=[rule], limit=4, offset=offset)
            self.assertEqual(page['total'], len(expected))
            self.assertEqual([(r['row'], [x['zh'], x['en']]) for r in page['rows']
                              for x in r['issues'] if x['code'] == 'business'], expected[offset:offset+4])

        def findings(**options):
            page = self.check(code='business', rules=[dict(rule, **options)], limit=100)
            return {r['row']: x['en'] for r in page['rows'] for x in r['issues'] if x['code'] == 'business'}

        self.assertNotIn(0, findings(workdays=[]))
        self.assertEqual(findings(as_of='2026-07-08')[4], cases['messages']['schedule'][1])
        self.assertNotIn(6, findings(as_of='2026-07-08'))
        self.assertNotIn(12, findings(tolerance=0.001))
        self.check(status=400, rules=[dict(rule, workdays=rule['holidays'])])
        self.check(status=400, rules=[dict(rule, refund='Paid')])

    def _audit_fixture(self):
        case = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))['audit']
        case['expected']['engine_version'] = finance.ENGINE_VERSION
        rows = [dict(zip(case['columns'], row, strict=True)) for row in case['rows']]
        rows[0]['ID'] = {'value': 'AX', 'quote': 'private evidence'}
        rows[2]['Notes'] = 'private record'
        rows[3]['Paid'] = {'value': 70}
        rows[5]['Refund'] = {'value': 20}
        self.put(dict(mode='rows', rows=rows, source_document={'html': 'private document'}))
        return case

    def _report(self, rule, fmt='json', *, head=0, status=200, audit=None, **params):
        request = dict(version=head, rules=[] if rule is None else [rule],
                       audit={'row': 0, 'rule': 0, 'format': fmt, **(audit or {})},
                       **params)
        response = self.client.post('/task/sample/result/quality', json=request)
        self.assertEqual(response.status_code, status, response.text[:300])
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        if status == 200:
            self.assertEqual(response.headers['content-disposition'], f'attachment; filename="Installment_Audit.{fmt}"')
            self.assertEqual(response.headers['x-content-type-options'], 'nosniff')
            self.assertTrue(response.headers['content-type'].startswith('text/csv' if fmt == 'csv' else 'application/json'))
        else:
            self.assertNotIn('content-disposition', response.headers)
        for secret in ('private', 'AX', 'token-secret', 'sample.xlsx'):
            self.assertNotIn(secret, response.text)
        return response

    def test_audit_export_combines_both_views_once_and_escapes_negative_cells(self):
        case = self._audit_fixture()
        rule = case['rule']
        expected = {k: v for k, v in case['expected'].items() if k not in ('view', 'offset', 'limit', 'total')}
        with patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as read:
            result = self._report(rule, audit=dict(view='allocations'), offset=2, limit=1)
            read.assert_called_once()
        self.assertEqual(result.json(), dict(version=0, draft=False,
                                             audit=dict(expected, allocations=case['allocations'])))
        raw = self._report(rule, 'csv', audit=dict(version=0), offset=9, limit=2).content
        self.assertTrue(raw.startswith(b'\xef\xbb\xbf'))
        records = list(csv.DictReader(StringIO(raw.decode('utf-8-sig'))))
        self.assertEqual({r['engine_version'] for r in records}, {finance.ENGINE_VERSION})
        self.assertEqual([r['record'] for r in records], ['summary'] + ['entry'] * 7 + ['allocation'] * 3)
        self.assertEqual({(r['version'], r['draft'], r['currency'], r['as_of']) for r in records},
                         {('0', 'false', 'CNY', '2026-07-07')})
        self.assertEqual([records[0][key] for key in ('gross', 'refund', 'paid', 'due', 'unpaid', 'overdue')],
                         ['100', '20', '80', '100', '20', '20'])
        self.assertEqual((records[1]['deadline'], records[1]['holidays'], records[1]['workdays']),
                         ('2026-07-07', '["2026-07-06"]', '["2026-07-04"]'))
        self.assertEqual([records[6][key] for key in ('row', 'refund', 'net')], ['5', '20', "'-20"])
        self.assertEqual(records[7]['included'], 'false')
        self.assertEqual([(r['payment_row'], r['plan_row'], r['amount']) for r in records[-3:]],
                         [('4', '1', '30'), ('3', '1', '10'), ('3', '0', '40')])
        self.assertFalse(any(cell.startswith(('=', '+', '-', '@')) for r in records for cell in r.values()))
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def _versions(self):
        result = self.client.get('/task/sample/versions').raise_for_status().json()
        return {item['version']: item.get('finance') for item in result['versions']}

    def test_audit_snapshot_replay_and_current_exports(self):
        rule = self._audit_fixture()['rule']
        implicit = {k: v for k, v in rule.items() if k != 'as_of'}
        tax = dict(type='tax', column='Tax', base='Net', rate='Rate')

        with patch('backend.quality_rules.date', ReviewDay):
            for _ in range(2):
                self.assertEqual(self.check(rules=[implicit])['review_date'], '2026-07-07')
            self.revise(confirmed=[0], finance_rules=[tax, implicit])
        self.revise(version=1, changes=[dict(row=3, field='Paid', value=80)],
                    finance_rules=[dict(rule, as_of='2026-07-08')])
        listed = self._versions()
        self.assertIsNone(listed[0])
        self.assertEqual(listed[1]['review_date'], '2026-07-07')
        expected = json.dumps(dict(rule, tolerance=0), sort_keys=True, separators=(',', ':'))
        digest = hashlib.sha256(expected.encode()).hexdigest()
        self.assertEqual(listed[1]['rules'], [dict(rule=1, column='Total', contract='ID', payment='Paid',
                                                    as_of='2026-07-07', sha256=digest)])
        self.assertNotEqual(listed[1]['sha256'], listed[2]['sha256'])
        request = dict(version=1, row=0, rule=1, source='snapshot')
        frozen = self.check(version=2, audit=request)['audit']
        self.assertEqual(frozen['snapshot_sha256'], listed[1]['sha256'])
        self.assertEqual(frozen['snapshot_review_date'], '2026-07-07')
        self.assertEqual((frozen['sha256'], frozen['as_of'], frozen['paid'], frozen['overdue']),
                         (digest, '2026-07-07', '80', '20'))
        self.assertEqual(self._report(None, head=2, audit=dict(request, rule=0, version=2)).json()['audit']['paid'],
                         '150')
        current = dict(rule, as_of='2026-07-06')
        recalc = dict(request, source='current', rule=0)
        latest = self.check(version=2, audit=recalc, rules=[current])['audit']
        self.assertNotIn('snapshot_sha256', latest)
        self.assertNotIn('snapshot_review_date', latest)
        self.assertEqual((latest['as_of'], latest['paid']), ('2026-07-06', '100'))
        self.assertNotEqual(latest['sha256'], digest)
        for selection, definition, details in ((request, None, frozen), (recalc, current, latest)):
            report = self._report(definition, head=2, audit=selection).json()
            self.assertEqual((report['version'], report['draft']), (1, False))
            self.assertEqual(report['audit']['entries'], details['entries'])
            csv_data = self._report(definition, 'csv', head=2, audit=selection).content
            rows = list(csv.DictReader(StringIO(csv_data.decode('utf-8-sig'))))
            for key in ('sha256', 'source', 'as_of', 'rule', 'snapshot_sha256', 'snapshot_review_date',
                        'engine_version', 'snapshot_engine_version'):
                if key not in details:
                    self.assertNotIn(key, report['audit'])
                    self.assertNotIn(key, rows[0])
                    continue
                self.assertEqual(report['audit'][key], details[key])
                self.assertEqual({row[key] for row in rows}, {str(details[key])})
        self.assertEqual(self._versions(), listed)

    @patch('backend.quality_rules.date', ReviewDay)
    def test_financial_snapshot_engine_diff_and_legacy_replay(self):
        rule = self._audit_fixture()['rule']
        tax = dict(type='tax', column='Tax', base='private column', rate='Rate', precision={'rmb': 1})
        payment = dict(rule, as_of='2026-07-08', holidays=['2026-07-08'], workdays=['2026-07-11'],
                       grace_days=4)
        current = [payment, dict(tax, precision={'jpy': 0, 'KWD': 4}, rounding='HALF_EVEN')]
        with patch.object(finance, 'ENGINE_VERSION', '0.9.0'):
            self.revise(confirmed=[0], finance_rules=[tax, rule], finance_review_date='2026-07-06')
        self.revise(version=1, confirmed=[0], finance_rules=current)
        listed = self._versions()
        self.assertEqual(listed[1]['engine_version'], '0.9.0')
        self.assertEqual(listed[2]['engine_version'], finance.ENGINE_VERSION)
        compare = dict(version=1, rules=current)
        with patch.object(result_pages, 'iter_rows', side_effect=AssertionError('Read ledger')), \
             patch.object(revision_history, 'read_snapshot', side_effect=AssertionError('Read result blob')):
            result = self.check(version=2, compare_finance=compare)
        self.assertNotIn('private', json.dumps(result))
        self.assertEqual(result['snapshot_sha256'], listed[1]['sha256'])
        self.assertEqual((result['version'], result['engine_version'], result['snapshot_engine_version']),
                         (1, finance.ENGINE_VERSION, '0.9.0'))
        delta = {(r['field'], r['type'], r['snapshot_rule'], r['current_rule']): (r['before'], r['after'])
                 for r in result['changes']}
        self.assertEqual(len(delta), len(result['changes']))
        self.assertEqual(delta.pop(('engine_version', None, None, None)), ('0.9.0', finance.ENGINE_VERSION))
        self.assertEqual(delta.pop(('review_date', None, None, None)), ('2026-07-06', '2026-07-07'))
        self.assertEqual(delta, {
            ('rounding', 'tax', 0, 1): ('HALF_UP', 'HALF_EVEN'),
            ('precision', 'tax', 0, 1): ({'CNY': 1}, {'JPY': 0, 'KWD': 4}),
            ('as_of', 'installments', 1, 0): ('2026-07-07', '2026-07-08'),
            ('grace_days', 'installments', 1, 0): (2, 4),
            ('holidays', 'installments', 1, 0): (['2026-07-06'], ['2026-07-08']),
            ('workdays', 'installments', 1, 0): (['2026-07-04'], ['2026-07-11']),
        })
        audit = dict(row=0, rule=1, version=1, source='snapshot')
        replayed = self.check(version=2, audit=audit)['audit']
        self.assertEqual(replayed['paid'], '80')
        self.assertEqual(replayed['snapshot_engine_version'], '0.9.0')
        self.assertEqual(replayed['engine_version'], finance.ENGINE_VERSION)
        # Simulate a pre-versioning row. Its original digest must remain valid.
        with self.factory() as db:
            row = db.get(database.FinanceRuleSnapshot, ('sample', 1))
            raw = json.loads(row.rules_json)
            del raw['engine_version']
            row.rules_json = finance.rule_json(raw)
            row.sha256 = legacy = finance.rule_sha256(dict(review_date=raw['review_date'], rules=raw['rules']))
            db.commit()
        self.assertNotEqual(legacy, listed[1]['sha256'])
        self.assertIsNone(self._versions()[1]['engine_version'])
        diff = self.check(version=2, compare_finance=compare)
        self.assertEqual(diff['changes'][0], dict(field='engine_version', type=None, snapshot_rule=None,
                                                  current_rule=None, before=None, after=finance.ENGINE_VERSION))
        report = self._report(None, head=2, audit=audit).json()['audit']
        self.assertEqual((report['snapshot_engine_version'], report['paid'], report['snapshot_sha256']),
                         (None, '80', legacy))
        csv_data = self._report(None, 'csv', head=2, audit=audit).content
        rows = csv.DictReader(StringIO(csv_data.decode('utf-8-sig')))
        self.assertEqual({(r['snapshot_engine_version'], r['engine_version']) for r in rows},
                         {('', finance.ENGINE_VERSION)})
        target = dict(task_id='sample', version=2, target_version=1)
        self.client.post('/results/rollback', json={'items': [target]}).raise_for_status()
        self.assertEqual(self._versions()[3]['sha256'], legacy)
        self.assertIsNone(self._versions()[3]['engine_version'])
        self.assertEqual(self.engine.pool.checkedout(), 0)

    @patch('backend.quality_rules.date', ReviewDay)
    def test_finance_diff_defaults_reordering_and_ambiguous_targets(self):
        rule = self._audit_fixture()['rule']
        implicit = {k: v for k, v in rule.items() if k != 'as_of'}
        discount = dict(type='discount', column='Net', base='Gross', discount='Deduct', precision={'rmb': 2})
        refund = dict(type='refund', column='Return', base='Original', refund='Credit')
        self.revise(confirmed=[0], finance_rules=[rule, discount, refund])

        def compare(rules):
            return self.check(version=1, compare_finance=dict(version=1, rules=rules))['changes']

        equivalent = dict(discount, precision={'CNY': 2}, rounding='HALF_UP', tolerance=0)
        self.assertEqual(compare([equivalent, implicit, refund]), [])
        self.assertEqual(compare([]), [
            dict(field='rule', type=kind, snapshot_rule=i, current_rule=None, before=True, after=None)
            for i, kind in enumerate(('installments', 'discount', 'refund'))])
        direct = dict(type='installments', column='Total', contract='ID', payment='Paid')
        changed = compare([direct, dict(discount, rounding='HALF_EVEN'), dict(refund, tolerance=0.01)])
        self.assertEqual({r['field']: (r['before'], r['after']) for r in changed}, {
            'bindings': (False, True), 'grace_days': (2, 0), 'grace_mode': ('business', 'calendar'),
            'holidays': (['2026-07-06'], []), 'workdays': (['2026-07-04'], []), 'allocation': ('fifo', 'direct'),
            'rounding': ('HALF_UP', 'HALF_EVEN'), 'tolerance': (0, 0.01)})
        ambiguous = compare([rule, refund, dict(discount, tolerance=0.5), dict(discount, tolerance=0.75)])
        self.assertEqual([(r['field'], r['snapshot_rule'], r['current_rule']) for r in ambiguous],
                         [('rule', 1, None), ('rule', None, 2), ('rule', None, 3)])

    def test_finance_diff_rejects_mixed_modes_expired_versions_and_tampering(self):
        rule = self._audit_fixture()['rule']
        forged = dict(rule, engine_version='0.1.0')
        item = dict(task_id='sample', version=0, confirmed=[0], finance_rules=[forged])
        self.assertEqual(self.client.post('/results/revisions', json=dict(items=[item])).status_code, 400)
        self.revise(confirmed=[0], finance_rules=[rule])
        request = dict(version=1, rules=[rule])
        for invalid in (None, [], {}, dict(request, version=True), dict(request, rules=None),
                        dict(request, engine_version='private'), dict(request, rules=[forged]),
                        dict(request, rules=[dict(type='required', column='private')])):
            with self.subTest(compare=invalid):
                self.assertNotIn('private', str(self.check(version=1, compare_finance=invalid, status=400)))
        for invalid in (dict(changes=[]), dict(rules=[rule]), dict(limit=1),
                        dict(audit=dict(row=0, rule=0, source='snapshot', version=1, format='csv'))):
            self.check(version=1, compare_finance=request, status=400, **invalid)
        self.check(version=0, compare_finance=request, status=409)
        self.check(version=1, compare_finance=dict(request, version=0), status=409)
        self.check(version=1, compare_finance=dict(request, version=2), status=409)
        self.revise(version=1, confirmed=[], finance_rules=[rule])
        self.revise(version=2, confirmed=[], finance_rules=[rule])
        with patch.dict(os.environ, A23_REVISION_HISTORY_LIMIT='1'):
            self.check(version=3, compare_finance=request, status=409)
        for value in ('9.0.0', None, '=private()', ['private']):
            with self.factory() as db:
                row = db.get(database.FinanceRuleSnapshot, ('sample', 1))
                raw = dict(json.loads(row.rules_json), engine_version=value)
                row.rules_json = finance.rule_json(raw)
                if value != '9.0.0':
                    # A rebuilt checksum must not allow arbitrary text in the engine label.
                    row.sha256 = finance.rule_sha256({k: v for k, v in raw.items() if k not in ('task_id', 'version')})
                db.commit()
            self.assertEqual(self._versions()[1], dict(damaged=True, rules=[]))
            self.assertNotIn('private', str(self.check(version=3, compare_finance=request, status=409)))
            self._report(None, head=3, audit=dict(source='snapshot', version=1), status=409)

    def test_audit_snapshot_rejects_untrusted_and_tampered_definitions(self):
        rule = self._audit_fixture()['rule']
        change = dict(task_id='sample', version=0, confirmed=[0])
        for invalid in (None, {}, [dict(rule, sha256='x')], [dict(type='required', column='Paid')], [rule] * 33,
                        [rule, rule],
                        [dict(rule, as_of='2026-02-30')], [dict(rule, workdays=rule['holidays'])]):
            response = self.client.post('/results/revisions', json={'items': [dict(change, finance_rules=invalid)]})
            self.assertEqual(response.status_code, 400)
        request = dict(row=0, rule=0, source='snapshot')
        self._report(None, audit=request, status=400)
        self._report(None, audit=dict(request, version=0), status=409)
        self.revise(confirmed=[0], finance_rules=[rule])
        request.update(version=1)
        self._report(rule, head=1, audit=request, status=400)
        self._report(None, head=1, audit=dict(request, rule=1), status=400)
        self._report(rule, head=1, audit=dict(request, source='fallback'), status=400)
        self._report(None, head=1, audit=request, changes=[dict(row=3, field='Paid', value=99)], status=400)
        self.revise(version=1, confirmed=[0])
        self.assertIsNone(self._versions()[2])
        self._report(None, head=2, audit=dict(request, version=2), status=409)
        with self.factory() as db:
            row = db.get(database.FinanceRuleSnapshot, ('sample', 1))
            row.rules_json = row.rules_json.replace('2026-07-07', '2026-07-08')
            db.commit()
        self.assertEqual(self._versions()[1], dict(damaged=True, rules=[]))
        self.assertIn('damaged', self._report(None, head=2, audit=request, status=409).text)
        self._report(rule, head=2, audit=dict(request, source='current'))
        rollback = dict(task_id='sample', version=2, target_version=1)
        self.assertEqual(self.client.post('/results/rollback', json={'items': [rollback]}).status_code, 409)
        self.assertEqual(max(self._versions()), 2)

    def test_audit_snapshot_cross_day_atomic_save_eviction_rollback_and_restore(self):
        rule = self._audit_fixture()['rule']
        implicit = {k: v for k, v in rule.items() if k != 'as_of'}
        self.put(dict(mode='rows', rows=[{'ID': 'X'}]), task='zz')
        item = dict(task_id='sample', version=0, review_delta=dict(confirmed=[0]), finance_rules=[implicit, rule],
                    finance_review_date='2026-07-07')
        for invalid in ('2026-02-29', None, 123):
            invalid_item = dict(item, finance_review_date=invalid)
            response = self.client.post('/results/revisions', json={'items': [invalid_item]})
            self.assertEqual(response.status_code, 400)
        conflict = dict(item, task_id='zz', version=1)
        response = self.client.post('/results/revisions', json={'items': [item, conflict]})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self._versions(), {0: None})
        with self.factory() as db:
            self.assertEqual(db.query(database.FinanceRuleSnapshot).count(), 0)
        with patch.dict(os.environ, A23_REVISION_HISTORY_LIMIT='1'):
            self.client.post('/results/revisions', json={'items': [item]}).raise_for_status()
            first = self._versions()[1]
            self.assertEqual([r['as_of'] for r in first['rules']], ['2026-07-07'] * 2)
            self.assertEqual(first['rules'][0]['sha256'], first['rules'][1]['sha256'])
            self.revise(version=1, confirmed=[], finance_rules=[])
            target = dict(task_id='sample', version=2, target_version=1)
            self.client.post('/results/rollback', json={'items': [target]}).raise_for_status()
            self.assertEqual(self._versions(), {3: first, 2: None, 0: None})
            for index in (0, 1):
                req = dict(source='snapshot', version=3, rule=index)
                self.assertEqual(self._report(None, head=3, audit=req).json()['audit']['paid'], '80')
            with self.factory() as db:
                self.assertEqual(db.query(database.FinanceRuleSnapshot.version).all(), [(3,)])
            restore = dict(task_id='sample', version=3)
            self.client.post('/results/restore', json={'items': [restore]}).raise_for_status()
            self.assertEqual(self._versions(), {4: None, 3: first, 0: None})
            self.revise(version=4, confirmed=[], finance_rules=[dict(type='tax', column='Tax', base='Net', rate='Rate')],
                        finance_review_date='2026-07-06')
            latest = self._versions()
            self.assertEqual(latest[5]['rules'], [])
            self.assertEqual(latest[5]['review_date'], '2026-07-06')
            self.assertNotIn(3, latest)

    def test_audit_original_retained_current_and_draft_calculations_never_mix(self):
        rule = self._audit_fixture()['rule']
        first = dict(row=3, field='Paid', value=80)
        second = dict(row=5, field='Refund', value=2)
        self.revise(changes=[first])
        self.revise(version=1, changes=[second])
        for target, paid in enumerate(('80', '90', '108')):
            with self.subTest(target=target):
                selecting = dict(row=0, rule=0, version=target)
                page = self.check(version=2, rules=[rule], audit=selecting)
                self.assertEqual((page['version'], page['row_count'], page['audit']['paid']), (target, 8, paid))
                result = self._report(rule, head=2, audit=selecting).json()
                self.assertEqual((result['version'], result['draft'], result['audit']['paid']), (target, False, paid))
                self.assertEqual(result['audit']['entries'], page['audit']['entries'])
                self._report(rule, head=2, audit=selecting, changes=[second], status=400)
        draft = self._report(rule, head=2, changes=[dict(second, value=4)]).json()
        self.assertEqual((draft['version'], draft['draft'], draft['audit']['paid']), (2, True, '106'))
        self.assertEqual(self._report(rule, head=2).json()['audit']['paid'], '108')
        self._report(rule, head=1, audit=dict(version=0), status=409)
        self._report(rule, head=2, audit=dict(version=3), status=409)
        self.revise(version=2, changes=[dict(first, value=1)])
        with patch.dict(os.environ, A23_REVISION_HISTORY_LIMIT='1'):
            self._report(rule, head=3, audit=dict(version=1), status=409)
            self.assertEqual(self._report(rule, head=3, audit=dict(version=0)).json()['audit']['paid'], '80')
        with self.factory() as db:
            db.query(database.ResultRevisionHistory).filter_by(task_id='sample', version=1).update({'snapshot': b'bad'})
            db.commit()
        self._report(rule, head=3, audit=dict(version=1), status=409)
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_audit_large_retained_delta_uses_streamed_original_with_projected_patches(self):
        rows = [dict(ID='X', CCY='CNY', Paid=1, Total=300) for _ in range(300)]
        rows[0]['Paid'] = dict(value=1, quote='private')
        self.put(dict(mode='rows', rows=rows, source_document={'html': 'private ' * 40000}))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid')
        self.revise(changes=[dict(row=299, field='Paid', value=9)], finance_rules=[rule],
                    finance_review_date='2026-08-30')
        self.revise(version=1, changes=[dict(row=0, field='Paid', value=2)])
        with patch.object(revision_history, 'read_snapshot', side_effect=AssertionError('full read')), \
                patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as streamed:
            details = self._report(rule, head=2, audit=dict(version=1)).json()['audit']
            streamed.assert_called_once()
        self.assertEqual((len(details['entries']), details['paid'], details['entries'][299]['gross']),
                         (300, '308', '9'))
        self.assertEqual(details['allocations'], [])
        replay = self._report(None, head=2, audit=dict(version=1, source='snapshot')).json()['audit']
        self.assertEqual((replay['entries'], replay['as_of']), (details['entries'], '2026-08-30'))
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_audit_legacy_resize_uses_the_older_schema_and_its_own_row_count(self):
        row = dict(ID='@token-secret', CCY='JPY', Paid=20, Total=20)
        self.put(dict(mode='rows', rows=[row]))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid')
        for values in ([row, dict(row, ID='=private', Paid=10, Total=10)], [dict(Name='sample.xlsx')]):
            self.client.post('/save', json=dict(task_id='sample', mode='rows', columns=list(values[0]),
                                               rows=values)).raise_for_status()
        selected = dict(version=1, row=1, rule=0)
        result = self.check(version=2, audit=selected, rules=[rule])
        self.assertEqual((result['row_count'], result['audit']['paid']), (2, '10'))
        self.assertEqual(self._report(rule, head=2, audit=selected).json()['audit']['entries'][0]['row'], 1)
        self._report(rule, head=2, audit=dict(version=1, row=2), status=400)
        self._report(rule, head=2, audit=dict(version=0, row=1), status=400)

    def test_audit_download_pins_version_across_wal_change_and_final_csv_size_check(self):
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql('PRAGMA journal_mode=WAL').scalar(), 'wal')
        original = result_pages.iter_rows
        self.put(dict(mode='rows', rows=[dict(ID='K', CCY='USD', Paid=2, Total=3, Planned=3, Due='2026-07-01')]))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', as_of='2026-07-07')

        def advance(*args):
            with self.factory() as writer:
                item = dict(task_id='sample', version=0, changes=[dict(row=0, field='Paid', value=3)])
                result_revisions.apply(writer, {'items': [item]})
            return original(*args)

        with patch.object(result_pages, 'iter_rows', side_effect=advance):
            data = self._report(rule).json()
        self.assertEqual((data['version'], data['audit']['paid'], data['audit']['unpaid']), (0, '2', '1'))
        self.assertEqual(data['audit']['allocations'], [dict(payment_row=0, plan_row=0, amount='2')])
        self._report(rule, status=409)
        raw = self._report(rule, 'csv', head=1).content
        with patch.object(result_exports, '_AUDIT_LIMIT', len(raw)):
            self.assertEqual(self._report(rule, 'csv', head=1).content, raw)
        with patch.object(result_exports, '_AUDIT_LIMIT', len(raw)-1):
            self._report(rule, 'csv', head=1, status=413)
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_audit_export_validation_limits_and_failures_never_return_partial_files(self):
        rule = self._audit_fixture()['rule']
        for value in (None, False, '1', {}, -1, 2**63):
            self._report(rule, audit=dict(version=value), status=400)
        for value in (None, False, ['csv'], 'csv.exe', '../private'):
            self._report(rule, fmt=value, status=400)
        with api_client(self.app, authenticated=False) as guest:
            body = dict(version=0, rules=[rule], audit=dict(row=0, rule=0, format='json'))
            self.assertEqual(guest.post('/task/sample/result/quality', json=body).status_code, 401)
        self._report(rule, changes=[dict(row=6, field='Date', value='private')], status=409)
        with patch.object(result_exports, '_AUDIT_LIMIT', 5):
            self._report(rule, status=413)
        created = []

        def spill(**kwargs):
            stream = self.enterContext(tempfile.SpooledTemporaryFile(**{**kwargs, 'max_size': 50}))
            created.append(stream)
            return stream

        with patch.object(result_exports, 'SpooledTemporaryFile', spill):
            with patch.object(result_exports._InstallmentReport, 'link', side_effect=OSError(errno.ENOSPC, 'private')):
                self._report(rule, status=507)
            self.assertTrue(all(stream.closed for stream in created))
            with self.factory() as db:
                report = result_quality.check(db, 'sample', body)
                self.assertFalse(db.in_transaction())

            async def disconnect(*args):
                raise RuntimeError('disconnected')

            with self.assertRaisesRegex(RuntimeError, 'disconnected'):
                asyncio.run(report({'type': 'http', 'asgi': {'spec_version': '2.4'}}, disconnect, disconnect))
            self.assertTrue(all(stream.closed for stream in created))
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertFalse(list(storage_cleanup.temp_dir().iterdir()))

    def test_audit_golden_split_receipt_overrides_and_separate_currency(self):
        case = self._audit_fixture()
        lookup = dict(rules=[case['rule']], audit=dict(row=0, rule=0))
        # A cache hit for the standard check cannot replace or retain the ledger.
        normal = self.check(rules=lookup['rules'], code='business')
        self.assertEqual([r['row'] for r in normal['rows']], [0])
        with patch.object(result_revisions, 'load_result', side_effect=AssertionError('Full read')), \
             patch.object(result_pages, 'iter_rows', wraps=result_pages.iter_rows) as streamed:
            result = self.check(**lookup)
            streamed.assert_called_once()
        self.assertEqual(result, dict(version=0, audit=case['expected']))
        self.assertNotIn('private', json.dumps(result))
        self.assertNotIn('AX', json.dumps(result))
        # Also allow a row with no flags. A matching ID with a different currency
        # must never contribute a receipt or a balance.
        lookup['audit']['row'] = 7
        other = self.check(**lookup)['audit']
        self.assertEqual((other['currency'], other['paid'], other['unpaid'], other['reason']), ('USD', '100', '0', None))
        self.assertEqual([r['row'] for r in other['entries']], [7])
        for view, expected in [('entries', case['expected']['entries']), ('allocations', case['allocations'])]:
            for offset in (0, 2, 4, 6, 200):
                with self.subTest(view=view, offset=offset):
                    actual = self.check(audit=dict(row=2, rule=1, view=view), limit=2, offset=offset,
                                        rules=[dict(type='required', column='ID'), case['rule']])['audit']
                    self.assertEqual(actual, dict(case['expected'], row=2, rule=1, view=view, offset=offset,
                                                  limit=2, total=len(expected), entries=expected[offset:offset+2]))
        self.assertEqual(self.check(rules=lookup['rules'], code='business'), normal)
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_audit_applies_edits_before_grouping_without_writing_or_reusing_stale_results(self):
        case = self._audit_fixture()
        lookup = dict(rules=[case['rule']], audit=dict(row=0, rule=0, view='allocations'))
        change = dict(row=5, field='Date', value='2026-07-08')
        amended = self.check(**lookup, changes=[change])['audit']
        self.assertEqual((amended['paid'], amended['refund'], amended['overdue'], amended['reason']),
                         ('100', '0', '0', None))
        self.assertEqual(amended['entries'][-1], dict(payment_row=3, plan_row=0, amount='60'))
        self.assertEqual(self.check(**lookup)['audit']['paid'], '80')
        switch = self.check(**lookup, changes=[dict(row=0, field='CCY', value='USD')])['audit']
        self.assertEqual((switch['currency'], switch['due'], switch['paid']), ('USD', '160', '100'))
        with self.factory() as db:
            self.assertEqual(db.query(ResultRevision).count(), 0)
        self.revise(changes=[change], confirmed=[0], rules_key='reviewed')
        self.check(status=409, **lookup)
        self.assertEqual(self.check(version=1, **lookup)['audit'], amended)
        with self.factory() as db:
            self.assertEqual(json.loads(db.query(ResultRevision).one().metadata_json)['confirmed'], [0])

    def test_audit_rejects_bad_coordinates_and_fails_closed_on_invalid_ledger(self):
        case = self._audit_fixture()
        rule = case['rule']
        anchor = dict(row=0, rule=0)
        for bad in (None, [], {}, dict(rule=0), dict(row=0), dict(anchor, view=[]), dict(anchor, view='total'),
                    dict(anchor, row=True), dict(anchor, row=-1), dict(anchor, row=8), dict(anchor, rule=False),
                    dict(anchor, rule=1), dict(anchor, filename='private'), dict(anchor, row=2**63)):
            with self.subTest(audit=bad):
                self.check(status=400, rules=[rule], audit=bad)
        self.check(status=400, rules=[dict(type='required', column='ID')], audit=anchor)
        lookup = dict(rules=[rule], audit=anchor)
        self.put(dict(fields={'Total': 100}), task='vertical')
        self.check(task='vertical', status=400, **lookup)
        self.check(status=400, **lookup, changes=[dict(row=7, field='unknown', value=1)])
        with patch('backend.quality_rules._MAX_INSTALLMENT_GROUPS', 3):
            self.check(status=413, **lookup)
        with patch('backend.quality_rules._MAX_FIFO_PLANS', 2):
            self.check(status=413, **lookup)
        for field, value, reason in [('Date', 'bad', 'payment_date'), ('Paid', -10, 'double_refund'),
                                     ('Refund', '$10', 'currency')]:
            result = self.check(**lookup, changes=[dict(row=5, field=field, value=value)])['audit']
            self.assertEqual((result['reason'], result['paid'], result['entries']), (reason, None, []))
        excess = self.check(**lookup, changes=[dict(row=5, field='Refund', value='100.001')])['audit']
        self.assertEqual((excess['paid'], excess['reason'], excess['unpaid']), ('-0.001', 'over_refund', None))
        self.assertIsNone(excess['entries'][0]['balance'])
        self.assertEqual(self.check(**lookup)['audit'], case['expected'])
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def targeted_ledger(self, name='targeted'):
        fixture = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        case = fixture[name]
        rows = [dict(zip(case['columns'], row, strict=True)) for row in case['rows']]
        self.put(dict(mode='rows', rows=rows))
        return case['rule'], case

    def test_refund_editor_reserves_other_credits_and_checks_exact_draft_before_revision(self):
        rule, case = self.targeted_ledger('exact')

        def page(row, **kw):
            return self.check(rules=[rule], audit=dict(view='refunds', rule=0, row=row, source='current'), **kw)['audit']

        # Opening an earlier credit restores its own deductions but reserves
        # later ones. Only two of the three eligible payments are selected.
        first = page(5, limit=2)
        self.assertEqual((first['total'], first['currency'], first['refund'], first['refund_precision']),
                         (3, 'CNY', '70.75', 2))
        self.assertTrue(first['explicit'] and first['unchanged'])
        self.assertEqual(first['entries'], [
            dict(payment_id='B-02', payment_row=3, available='30.5', selected='20.5'),
            dict(payment_id='=A-01', payment_row=2, available='80.25', selected='50.25')])
        self.assertEqual(page(5, offset=2, limit=2)['entries'],
                         [dict(payment_id='C-03', payment_row=4, available='20', selected=None)])
        second = page(6)
        self.assertEqual([(r['payment_row'], r['available']) for r in second['entries']],
                         [(4, '30.25'), (3, '40'), (2, '30')])
        self.assertNotIn('OTHER', str(second))
        self.assertNotIn('FX', str(second))
        self.assertNotIn('FUTURE', str(second))
        changes = [dict(row=6, field='Original', value='=A-01:15.25, B-02:25')]
        proposed = page(6, changes=changes)
        self.assertFalse(proposed['unchanged'])
        self.assertEqual([(p['payment_row'],p['selected']) for p in proposed['entries']],
                         [(2, '15.25'), (3, '25'), (4, None)])
        self.assertEqual(page(6), second)
        self.revise(changes=changes, finance_rules=[rule])
        self.assertTrue(page(6, version=1)['unchanged'])
        self.check(status=409, rules=[rule], audit=dict(view='refunds',rule=0,row=6))
        audit = self._report(None, head=1, audit=dict(source='snapshot', version=1)).json()['audit']
        self.assertEqual(audit['paid'], case['paid'])
        self.assertEqual([r['amount'] for r in audit['allocations']], ['14.75', '15', '20.25', '10'])
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_refund_editor_handles_bad_references_masks_secrets_and_rejects_noncurrent_views(self):
        rule, _ = self.targeted_ledger('exact')
        audit = dict(rule=0, row=6, view='refunds')
        def options(*changes, row=6):
            return self.check(rules=[rule], audit=dict(audit,row=row),
                              changes=[dict(row=i, field=field, value=value) for i,field,value in changes])['audit']

        # The selected invalid reference is repairable. A different unresolved
        # credit, a future payment or a non-credit row cannot supply balances.
        for value,reason in [('', 'refund_ref'), ('bad', 'refund_scope'), ('C-03:0', 'refund_amount')]:
            data = options((6,'Original',value))
            self.assertEqual((data['reason'], data['total'], data['explicit']), (reason,3,False))
            self.assertTrue(all(p['selected'] is None for p in data['entries']))
        self.assertEqual(options((5,'Original','missing'))['entries'], [])
        self.assertEqual(options(row=2)['entries'], [])
        self.assertEqual(options((6,'Date','2026-07-11'))['entries'], [])
        # No payment posted after the edited refund, even on the same day.
        early = options((5,'Original',''), (4,'Date','2026-07-02'), row=5)
        self.assertEqual([p['payment_row'] for p in early['entries']], [2,3])
        for private in ('sk-private-sample-key','C:\\private\\file','old,receipt','[Redacted]'):
            available = options((2,'Receipt',private), (5,'Original','B-02:30'), (5,'Refund','30'))
            self.assertEqual(available['total'], 2)
            self.assertNotIn(private, str(available))
            masked = options((4,'Receipt',private),(6,'Original',private),(6,'Paid','-5'))
            self.assertEqual(masked['entries'], [])
            self.assertNotIn(private, str(masked))
        unbound = {k:v for k,v in rule.items() if k not in ('payment_id','refund_ref')}
        self.check(rules=[unbound], audit=audit, status=400)
        for extra in (dict(version=0),dict(format='csv'),dict(format='json'),dict(source='snapshot')):
            self.check(rules=[rule], audit={**audit, **extra}, status=400)

    def test_refund_filters_and_suggestions_reserve_balances_across_the_full_ledger(self):
        rule, _ = self.targeted_ledger('exact')

        def page(*changes, **options):
            edits = [dict(row=row, field=field, value=value) for row, field, value in changes]
            return self.check(rules=[rule], changes=edits, offset=0, limit=1,
                              audit=dict(rule=0, row=6, view='refunds', suggest=True, **options))['audit']

        # Existing C/B deductions stay pinned for browsing. Automatic amounts
        # use A/B in source order and include matches outside this response.
        data = page()
        self.assertEqual((data['total'], len(data['entries']), data['entries'][0]['payment_id']), (3, 1, 'C-03'))
        self.assertEqual(data['suggestions'], [
            dict(payment_row=2, payment_id='=A-01', available='30', selected='30'),
            dict(payment_row=3, payment_id='B-02', available='40', selected='10.25')])
        found = page(search=' b-0 ')
        self.assertEqual((found['total'], found['entries'][0]['payment_id'], found['suggestions']), (1, 'B-02', []))
        for key in ('other', 'fx', 'future', 'nonexistent'):
            result = page(search=key, available_only=False)
            self.assertEqual((result['total'], result['entries'], result['suggestions']), (0, [], []))
        # A concurrent decrease exhausts A, which may be inspected but cannot be suggested.
        reduced = (2, 'Paid', '50.25')
        self.assertEqual(page(reduced, search='a-01')['total'], 0)
        zero = page(reduced, search='a-01', available_only=False)
        self.assertEqual((zero['total'], zero['entries'][0]['available'], zero['suggestions']), (1, '0', []))
        self.assertEqual([x['selected'] for x in page(reduced)['suggestions']], ['40', '0.25'])
        self.assertEqual(page((2, 'Paid', '80.259'))['suggestions'], [
            dict(payment_row=2, payment_id='=A-01', available='30.009', selected='30'),
            data['suggestions'][1]])
        self.assertEqual(page((6, 'Paid', '-40.251'))['suggestions'], [])
        self.assertEqual(page(), data)  # No proposal or overlay was persisted.

    def test_refund_suggestions_respect_limit_currency_precision_and_search_bounds(self):
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', planned='Plan',
                    due='Due', allocation='fifo', payment_id='Receipt', refund_ref='Original')
        rows = [dict(ID='X', CCY='JPY', Paid='1.99', Receipt=f'流水{i}', Original='', Plan='', Due='', Total='')
                for i in range(80)]
        rows[0].update(Plan=100, Total=100, Due='2025-02-01')
        rows.append(dict(ID='X', CCY='JPY', Paid=-17, Original=''))
        self.put(dict(mode='rows', rows=rows))
        audit = dict(row=80, rule=0, view='refunds')
        for bad in (dict(search='x' * 129), dict(search='💰' * 65), dict(search='abc\n'),
                    dict(search=None), dict(available_only=1), dict(suggest='true'),
                    dict(view='entries', search='流水'), dict(view='allocations', suggest=True)):
            self.check(status=400, rules=[rule], audit={**audit, **bad})
        result = self.check(rules=[rule], audit=dict(audit, suggest=True))['audit']
        self.assertEqual(result['suggestions'], [])  # Would need 17 payments after flooring to whole yen.
        edits = [dict(row=80, field='Paid', value='-16')]
        parts = self.check(rules=[rule], changes=edits, audit=dict(audit, suggest=True))['audit']['suggestions']
        self.assertEqual([(p['payment_row'], p['selected']) for p in parts], [(i, '1') for i in range(16)])
        lookup = self.check(rules=[rule], audit=dict(audit, search='流水79'))['audit']
        self.assertEqual((lookup['total'], lookup['entries'][0]['payment_row']), (1, 79))
        self.assertNotIn('suggestions', lookup)

    def test_refund_editor_paginates_receipts_and_pins_off_page_selections(self):
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', planned='Plan',
                    due='Due', allocation='fifo', payment_id='Receipt', refund_ref='Original', precision={'JPY':1})
        rows = [dict(ID='X', CCY='JPY', Paid=10, Receipt=f'P{i}', Original='', Plan='', Due='', Total='')
                for i in range(110)]
        rows[0].update(Plan=1099, Total=1099, Due='2025-02-01')
        rows.append(dict(ID='X', CCY='JPY', Paid=-1, Original='P109:0.1, P51:0.9'))
        rows.append(dict(ID='X', CCY='JPY', Paid=1, Receipt='LATE'))
        self.put(dict(mode='rows',rows=rows))
        items = []
        for offset in (0,50,100):
            detail = self.check(rules=[rule], offset=offset, limit=50,
                                audit=dict(row=110,rule=0,view='refunds'))['audit']
            self.assertEqual((detail['refund_precision'],detail['total']),(1,110))
            self.assertLessEqual(len(detail['entries']), 50)
            items.extend(detail['entries'])
        self.assertEqual([p['payment_row'] for p in items[:2]], [109,51])
        self.assertEqual(sorted(p['payment_row'] for p in items), list(range(110)))

    def test_exact_refund_pages_exports_and_historical_precision(self):
        rule, case = self.targeted_ledger('exact')
        report = self._report(rule).json()['audit']
        self.assertEqual(report['refund_precision'], 2)
        observed = []
        for i in (5, 6):
            page = self.check(rules=[rule], audit=dict(row=i, rule=0), offset=i, limit=1)['audit']
            self.assertEqual(page['entries'], [report['entries'][i]])
            for part in page['entries'][0]['refund_splits']:
                self.assertEqual(part['requested'], part['amount'])
                observed.append([i, part['payment_row'], part['payment_id'], part['requested'], part['before'], part['after']])
        self.assertEqual(observed, case['splits'])
        records = csv.DictReader(StringIO(self._report(rule, 'csv').content.decode('utf-8-sig')))
        splits = [r for r in records if r['record'] == 'refund_split']
        self.assertEqual([r['requested_amount'] for r in splits], [s[3] for s in case['splits']])
        self.assertTrue(all(r['requested_amount'] == r['refund_amount'] and r['refund_precision'] == '2'
                            for r in splits))
        self.assertEqual(splits[1]['refund_ref'], "'=A-01")
        high_precision = dict(rule, precision={'rmb': 3})
        edit = [dict(row=6, field='Original', value='C-03:10.251; B-02=29.999')]
        self._report(rule, changes=edit, status=409)
        self.revise(changes=edit, finance_rules=[high_precision])
        self.revise(version=1, changes=[dict(row=6, field='Original', value='C-03,B-02')], finance_rules=[rule])
        saved = self._report(None, head=2, audit=dict(source='snapshot', version=1)).json()['audit']
        self.assertEqual(saved['refund_precision'], 3)
        self.assertEqual([p['requested'] for p in saved['entries'][6]['refund_splits']], ['10.251', '29.999'])
        self._report(rule, head=2, audit=dict(version=1), status=409)
        current = self._report(rule, head=2).json()['audit']
        self.assertTrue(all('requested' not in p for p in current['entries'][6]['refund_splits']))
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_exact_refund_legacy_literal_precedence_and_safe_exports(self):
        rule, _ = self.targeted_ledger('exact')
        def edit(identifier, refs):
            return [dict(row=4, field='Receipt', value=identifier),
                    dict(row=6, field='Original', value=refs), dict(row=6, field='Paid', value='-10')]

        # A literal ID keeps its meaning even when it resembles a valid expression.
        for key in ('B-02:1', 'B-02=5,=A-01=5', 'A=B:C', 'C:03'):
            entry = self._report(rule, changes=edit(key, key)).json()['audit']['entries'][6]
            self.assertEqual(entry['refund_payment_row'], 4)
            self.assertNotIn('requested', entry['refund_splits'][0])
        refs = 'B-02:1, B-02'
        parts = self._report(rule, changes=edit('B-02:1', refs)).json()['audit']['entries'][6]['refund_splits']
        self.assertEqual([p['payment_row'] for p in parts], [4])
        edits = edit('A=B:C', 'A=B:C=10')
        entry = self._report(rule, changes=edits).json()['audit']['entries'][6]
        self.assertEqual((entry['refund_payment_row'], entry['refund_splits'][0]['requested']), (4, '10'))
        records = csv.DictReader(StringIO(self._report(rule, 'csv', changes=edits).content.decode('utf-8-sig')))
        row = next(r for r in records if r['record'] == 'entry' and r['row'] == '6')
        self.assertEqual((row['refund_payment_row'], row['requested_amount'], row['refund_amount']), ('4', '10', '10'))
        for secret in ('sk-private-sample-key', 'C:\\private\\item'):
            edits = edit(secret, 'B-02=1; ' + secret + ':9')
            for fmt in ('csv', 'json'):
                self.assertNotIn(secret, self._report(rule, fmt, changes=edits).text)
        self.assertFalse(list(storage_cleanup.temp_dir().iterdir()))

    def test_exact_rejections_block_whole_refund_and_never_spend_the_first_balance(self):
        rule, _ = self.targeted_ledger('exact')
        # The next refund can still draw the entire 60.50 from B.
        for value, reason in [('B-02:50; C-03:20.74', 'refund_sum'), ('B-02:50; FX:20.75', 'refund_scope'),
                              ('B-02:50; OTHER:20.75', 'refund_scope'), ('B-02:50; C-03', 'refund_mixed'),
                              ('B-02:40; C-03=30.75', 'refund_excess'), ('B-02:50; B-02=20.75', 'refund_duplicate'),
                              ('B-02:50; C-03=20.750', 'refund_precision'), ('B-02:50; C-03=+20.75', 'refund_amount'),
                              ('B-02=' + '1'*129, 'refund_amount')]:
            with self.subTest(value=value):
                changes = [dict(row=5, field='Original', value=value), dict(row=6, field='Paid', value='-60.5'),
                           dict(row=6, field='Original', value='B-02:60.50')]
                items = self.check(code='business', rules=[rule], changes=changes)['rows']
                self.assertEqual([item['row'] for item in items], [5])
                detail = self.check(audit=dict(row=5, rule=0), rules=[rule], changes=changes)['audit']
                self.assertEqual((detail['reason'], detail['paid'], detail['entries']), (reason, None, []))
                self._report(rule, changes=changes, status=409)

    def test_split_pages_exports_original_order_and_snapshot_replay(self):
        rule, case = self.targeted_ledger('split')
        def trace(entries):
            return [[row['row'], part['payment_row'], part['payment_id'], part['amount'], part['before'], part['after']]
                    for row in entries for part in row['refund_splits']]

        detail = self._report(rule).json()['audit']
        self.assertEqual(trace(detail['entries']), case['splits'])
        for i, entry in enumerate(detail['entries']):
            page = self.check(rules=[rule], audit=dict(rule=0, row=5), offset=i, limit=1)['audit']
            self.assertEqual(page['entries'], [entry])
            self.assertIsNone(entry['refund_payment_row'])
        raw = self._report(rule, 'csv').content.decode('utf-8-sig')
        parts = [r for r in csv.DictReader(StringIO(raw)) if r['record'] == 'refund_split']
        self.assertEqual([[int(r['row']), int(r['refund_payment_row']), r['refund_ref'], r['refund_amount'],
                           r['balance_before'], r['balance_after']] for r in parts],
                         [[i, j, "'" + k if k.startswith('=') else k, *rest] for i, j, k, *rest in case['splits']])
        self.assertTrue(all(r['refund'] == r['gross'] == '' for r in parts))
        # Refunds can be recorded out of chronological order. Resolve them in
        # time order, then seek their own details when emitting file-order rows.
        changes = [dict(row=5, field='Date', value='2026-07-09')]
        expected = [[5, 3, 'B-02', '60.5', '60.5', '0'], [5, 2, '=A-01', '10.25', '70.25', '60'],
                    [6, 4, 'C-03', '30.25', '30.25', '0'], [6, 2, '=A-01', '10', '80.25', '70.25']]
        with patch.object(result_exports, '_spool', lambda: tempfile.SpooledTemporaryFile(
                max_size=1, mode="w+", encoding="utf-8", newline="", dir=storage_cleanup.temp_dir())):
            draft = self._report(rule, changes=changes).json()
            self.assertTrue(draft['draft'])
            self.assertEqual(trace(draft['audit']['entries']), expected)
        self.revise(changes=changes, finance_rules=[rule])
        self.revise(version=1, changes=[dict(row=6, field='Original', value='=A-01')], finance_rules=[rule])
        saved = self._report(None, head=2, audit=dict(source='snapshot', version=1)).json()['audit']
        self.assertEqual(trace(saved['entries']), expected)
        self.assertEqual(saved['engine_version'], finance.ENGINE_VERSION)
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertFalse(list(storage_cleanup.temp_dir().iterdir()))

    def test_split_validation_is_atomic_for_invalid_tail_duplicates_and_excess(self):
        rule, case = self.targeted_ledger('split')
        # A later refund can spend the entire balance left before a failed split.
        for refs, error in [('C-03,FX', 'refund_scope'), ('C-03; C-03', 'refund_duplicate'),
                            ('C-03, OTHER', 'refund_scope'), ('C-03；B-02', 'refund_total'),
                            ('C-03;;B-02', 'refund_list'), ('C-03,', 'refund_list')]:
            with self.subTest(refs=refs):
                changes = [dict(row=5, field='Original', value=refs),
                           dict(row=5, field='Refund', value='90.76' if error == 'refund_total' else '1'),
                           dict(row=6, field='Original', value='C-03'), dict(row=6, field='Paid', value='-30.25')]
                findings = self.check(code='business', rules=[rule], changes=changes)
                self.assertEqual([row['row'] for row in findings['rows']], [5])
                ledger = self.check(audit=dict(row=5, rule=0), rules=[rule], changes=changes)['audit']
                self.assertEqual((ledger['paid'], ledger['entries'], ledger['reason']), (None, [], error))
                self._report(rule, changes=changes, status=409)
        self.assertEqual(self._report(rule).json()['audit']['paid'], case['paid'])

    def test_split_limits_legacy_literal_punctuation_and_redacted_unused_ids(self):
        rule, _ = self.targeted_ledger('split')
        def changes(ref, ident='C-03'):
            return [dict(row=4, field='Receipt', value=ident),
                    dict(row=6, field='Original', value=ref), dict(row=6, field='Paid', value='-10')]

        def lookup(edits):
            return self.check(audit=dict(row=6, rule=0), rules=[rule], changes=edits)['audit']

        for literal in ('A;B', 'C-03，=A-01', 'x,,y', 'A,A', 'x'*128):
            item = lookup(changes(literal, literal))['entries'][6]
            self.assertEqual(item['refund_payment_row'], 4)
            self.assertEqual(item['refund_splits'][0]['payment_id'], literal)
        for raw, error in [('A;'+'x'*129, 'refund_list'), (';'.join(map(str,range(17))), 'refund_list'),
                           ('A;'+'x'*2047, 'refund_ref'), (' ;C-03', 'refund_list'), ('A;B\x7f', 'refund_ref')]:
            self.assertEqual(lookup(changes(raw))['reason'], error)
        long_id = '付'*128
        item = lookup(changes('B-02;'+long_id, long_id))['entries'][6]
        self.assertIsNone(item['refund_payment_row'])
        self.assertEqual([r['payment_id'] for r in item['refund_splits']], [long_id])
        secret = 'sk-private-sample-key'
        for ref in ('=A-01,'+secret, secret+';=A-01'):
            edits = changes(ref, secret)
            detail = lookup(edits)
            self.assertNotIn(secret, str(detail))
            self.assertEqual(detail['entries'][6]['refund_ref'], '[Redacted]')
            for fmt in ('csv', 'json'):
                self.assertNotIn(secret, self._report(rule, fmt, changes=edits).text)
        with patch.object(result_exports._InstallmentReport, 'refund', side_effect=OSError(errno.ENOSPC, 'private')):
            self._report(rule, status=507)
        self.assertFalse(list(storage_cleanup.temp_dir().iterdir()))

    def test_targeted_same_day_ids_paged_drafts_replay_and_reports(self):
        rule, case = self.targeted_ledger()
        audit = dict(row=4, rule=0)
        # A refund and its payment are on different pages. The original row
        # number remains absolute even if the referenced receipt is not visible.
        def page(**kw):
            return self.check(rules=[rule], offset=4, limit=1, audit=audit, **kw)['audit']
        item = page()
        self.assertTrue(item['targeted'])
        self.assertEqual((item['paid'], item['entries'][0]['refund_payment_row']), ('120', 2))
        self.assertEqual(self.check(code='business', rules=[rule])['total'], 0)
        data = self._report(rule).json()['audit']
        self.assertTrue(data['targeted'])
        self.assertEqual([[r['payment_row'], r['plan_row'], r['amount'], r['payment_id']]
                          for r in data['allocations']], case['links'])
        self.assertEqual([[e['row'], e['refund_payment_row'], e['refund_ref']] for e in data['entries']
                          if e['refund_ref']], case['refunds'])
        self.assertFalse(data['entries'][-1]['included'])
        self.assertIsNone(data['entries'][-1]['payment_id'])
        raw = self._report(rule, 'csv').content.decode('utf-8-sig')
        records = list(csv.DictReader(StringIO(raw)))
        self.assertEqual((records[0]['targeted'], records[3]['payment_id'], records[5]['refund_ref'],
                          records[5]['refund_payment_row'], records[-3]['payment_id']),
                         ('true', "'=A-01", "'=A-01", '2', "'=A-01"))
        changes = [dict(row=4, field='Original', value='B-02')]
        self.assertEqual(page(changes=changes)['entries'][0]['refund_payment_row'], 3)
        self.assertEqual(page()['entries'][0]['refund_payment_row'], 2)
        self.revise(changes=changes, finance_rules=[rule])
        self.revise(version=1, changes=[dict(row=4, field='Original', value='=A-01')], finance_rules=[rule])
        v1 = self._report(None, head=2, audit=dict(source='snapshot', version=1)).json()['audit']
        self.assertEqual(v1['entries'][4]['refund_payment_row'], 3)
        self.assertEqual([r['amount'] for r in v1['allocations']], ['70', '50'])
        self.assertEqual(v1['paid'], data['paid'])
        self.assertEqual(page(version=2)['entries'][0]['refund_payment_row'], 2)
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_targeted_errors_are_scoped_block_export_and_never_charge_another_receipt(self):
        rule, case = self.targeted_ledger()
        for row, edit, reasons in case['edits']:
            if not reasons:
                continue
            with self.subTest(edit=edit, row=row):
                changes = [dict(row=row, field=k, value=v) for k, v in edit.items()]
                check = self.check(rules=[rule], changes=changes, code='business')
                self.assertEqual([r['row'] for r in check['rows']], [i for i, _ in reasons])
                audit = self.check(rules=[rule], changes=changes, audit=dict(row=row, rule=0))['audit']
                self.assertEqual((audit['reason'], audit['paid'], audit['entries']), (dict(reasons)[row], None, []))
                self._report(rule, changes=changes, status=409)
        changes = [dict(row=5, field='Original', value='FX')]
        self.revise(changes=changes, finance_rules=[rule])
        # Check a cached error, then select the other currency in the same contract.
        for _ in range(2):
            result = self.check(rules=[rule], version=1, code='business', limit=1)
            self.assertEqual((result['total'], result['rows'][0]['row']), (1, 5))
        other = self._report(rule, head=1, audit=dict(row=7)).json()['audit']
        self.assertEqual((other['currency'], other['paid']), ('USD', '30'))
        self._report(rule, 'csv', head=1, status=409)
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_targeted_missing_columns_private_labels_and_projection_budget(self):
        rows = [dict(ID='D', CCY='CNY', Paid='90', Due='2026-04-04', Plan=70, Total=70,
                     APIKey='opaque-value-908', Ref=''),
                dict(ID='D', CCY='CNY', Paid='-20', Ref='opaque-value-908')]
        self.put(dict(mode='rows', rows=rows))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', allocation='fifo',
                    due='Due', planned='Plan', payment_id='APIKey', refund_ref='Ref', as_of='2026-05-04')
        audit = dict(row=0, rule=0)
        missing = self.check(rules=[dict(rule, refund_ref='Absent')], audit=audit)['audit']
        self.assertEqual(missing['reason'], 'schedule')
        report = self._report(rule)
        self.assertNotIn('opaque-value', report.text)
        self.assertEqual(report.json()['audit']['entries'][1]['refund_payment_row'], 0)
        with patch('backend.quality_rules._MAX_INSTALLMENT_GROUPS', 1):
            self.check(rules=[rule], status=413, changes=[dict(row=0, field='Paid', value='90.0')])
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_targeted_file_order_same_row_partial_credit_and_redaction(self):
        secret = 'sk-private-example-reference'
        rows = [dict(ID='C', CCY='CNY', Paid=50, Planned=70, Total=70, Due='2026-07-01',
                     Receipt=secret, Original=secret, Refund='10'),
                dict(ID='C', CCY='CNY', Paid=50, Receipt='002'),
                dict(ID='C', CCY='CNY', Paid=-20, Original=secret)]
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', refund='Refund',
                    planned='Planned', due='Due', payment_id='Receipt', refund_ref='Original',
                    as_of='2026-07-10', allocation='fifo', tolerance=1)
        self.put(dict(mode='rows', rows=rows))
        for fmt in ('csv', 'json'):
            report = self._report(rule, fmt)
            self.assertNotIn(secret, report.text)
            self.assertIn('[Redacted]', report.text)
        detail = self.check(rules=[rule], audit=dict(rule=0, row=2))['audit']
        self.assertNotIn(secret, str(detail))
        self.assertEqual([r['refund_payment_row'] for r in detail['entries']], [0, None, 0])
        self.assertEqual([r['amount'] for r in report.json()['audit']['allocations']], ['20', '50'])
        for field, value, reason in [('Paid', '-40.01', 'refund_excess'), ('Original', 'A'*129, 'refund_ref')]:
            changes = [dict(row=2, field=field, value=value)]
            audit = self.check(rules=[rule], changes=changes, audit=dict(row=2, rule=0))['audit']
            self.assertEqual(audit['reason'], reason)

    def test_reversal_repayment_edits_rollback_and_historical_exports_recompute_every_link(self):
        fixture = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        case = fixture['reversal']
        rows = [dict(zip(case['columns'], row, strict=True)) for row in case['rows']]
        self.put(dict(mode='rows', rows=rows))
        rule = case['rule']
        totals = ('gross', 'refund', 'paid', 'due', 'unpaid', 'overdue', 'reason')

        def verify(detail, step):
            self.assertEqual(detail['engine_version'], fixture['engine_version'])
            self.assertEqual({k: detail[k] for k in totals}, {k: step[k] for k in totals})
            self.assertEqual(detail['allocations'], [dict(payment_row=r, plan_row=p, amount=a)
                                                      for r, p, a in step['allocations']])
            self.assertEqual(detail['entries'][8]['included'], step['version'] != 3)

        for step in case['steps']:
            version = step['version']
            with self.subTest(version=version):
                if 'change' in step:
                    row, key, value = step['change']
                    changes = [dict(row=row, field=key, value=value)]
                    draft = self._report(rule, head=version - 1, changes=changes).json()
                    self.assertTrue(draft['draft'])
                    verify(draft['audit'], step)
                    self.revise(version=version - 1, changes=changes, finance_rules=[rule])
                elif 'rollback' in step:
                    target = dict(task_id='sample', version=version - 1, target_version=step['rollback'])
                    self.client.post('/results/rollback', json={'items': [target]}).raise_for_status()
                report = self._report(rule, head=version).json()
                self.assertFalse(report['draft'])
                verify(report['audit'], step)
                pending = self.check(version=version, code='business', rules=[rule])
                self.assertEqual([r['row'] for r in pending['rows']], [row for row, _ in step['issues']])
                for offset in range(0, len(step['allocations']), 2):
                    page = self.check(version=version, rules=[rule], offset=offset, limit=2,
                                      audit=dict(row=0, rule=0, view='allocations'))['audit']
                    self.assertEqual(page['entries'], report['audit']['allocations'][offset:offset + 2])
                    self.assertEqual(page['total'], len(step['allocations']))

        head = case['steps'][-1]['version']
        for step in case['steps'][1:]:
            request = dict(source='snapshot', version=step['version'])
            frozen = self._report(None, head=head, audit=request).json()
            self.assertEqual(frozen['version'], step['version'])
            verify(frozen['audit'], step)
            raw = self._report(None, 'csv', head=head, audit=request).content.decode('utf-8-sig')
            csv_links = [[int(row['payment_row']), int(row['plan_row']), row['amount']]
                         for row in csv.DictReader(StringIO(raw)) if row['record'] == 'allocation']
            self.assertEqual(csv_links, step['allocations'])
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_fifo_credits_use_posting_date_then_row_with_unapplied_credits_carried_forward(self):
        rows = [dict(ID='C', CCY='USD', Planned=100, Due='2026-07-03', Total=100),
                dict(ID='C', CCY='USD', Paid=70, Date='2026-07-02'),
                dict(ID='C', CCY='USD', Refund=55, Date='2026-07-01'),
                dict(ID='C', CCY='USD', Paid=40, Date='2026-07-01'),
                dict(ID='C', CCY='USD', Paid=-20, Date='2026-07-02'),
                dict(ID='C', CCY='USD', Paid=65, Date='2026-07-02')]
        self.put(dict(mode='rows', rows=rows))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', as_of='2026-07-03',
                    planned='Planned', due='Due', refund='Refund', allocation='fifo')
        audit = dict(row=0, rule=0, view='allocations')
        # With dates, the first two July 1 entries produce a 15 credit
        # against July 2. Without a date binding, file order is authoritative.
        for definition, links in [(dict(rule, payment_date='Date'), [(1, '35'), (5, '65')]),
                                  (rule, [(1, '15'), (3, '20'), (5, '65')])]:
            result = self.check(rules=[definition], audit=audit)['audit']
            self.assertEqual((result['paid'], result['refund'], result['reason']), ('100', '75', None))
            self.assertEqual(result['entries'], [dict(payment_row=i, plan_row=0, amount=a) for i, a in links])
        early = self.check(rules=[dict(rule, payment_date='Date', as_of='2026-07-01')], audit=audit)['audit']
        self.assertEqual((early['paid'], early['reason'], early['entries']), ('-15', 'over_refund', []))

    def test_fifo_credits_offset_their_receipt_before_later_funds_then_cap_the_net_pool(self):
        rows = [dict(ID='C', CCY='USD', Planned=100, Due='2026-06-28', Total=100),
                dict(ID='C', CCY='USD', Paid=50, Refund=-20, Date='2026-06-30'),
                dict(ID='C', CCY='USD', Paid=45, Date='2026-06-30'),
                dict(ID='C', CCY='USD', Paid=25, Date='2026-07-01'),
                dict(ID='C', CCY='USD', Paid=-30, Date='2026-07-02')]
        self.put(dict(mode='rows', rows=rows))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', as_of='2026-07-02',
                    planned='Planned', due='Due', payment_date='Date', refund='Refund', allocation='fifo')
        args = dict(rules=[rule], audit=dict(row=0, rule=0, view='allocations'))
        ledger = self.check(**args)['audit']
        self.assertEqual((ledger['gross'], ledger['refund'], ledger['paid'], ledger['overdue']), ('120', '50', '70', '30'))
        self.assertEqual(ledger['entries'], [dict(payment_row=1, plan_row=0, amount='30'),
                                             dict(payment_row=2, plan_row=0, amount='40')])
        # A later reversal cannot absorb the earlier net amount until included.
        rule['as_of'] = '2026-07-01'
        earlier = self.check(**args)['audit']
        self.assertIsNone(earlier['reason'])
        self.assertEqual(earlier['entries'], [dict(payment_row=i, plan_row=0, amount=n)
                                              for i, n in enumerate(['30', '45', '25'], 1)])

    def test_audit_direct_unknown_schedule_signed_adjustment_and_calendar_grace(self):
        self.put(dict(rows=[dict(ID='K', CCY='KWD', Paid='1.5e-2', Total='0.012'),
                            dict(ID='K', CCY='KWD', Paid='(0.003)')]))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', as_of='2026-07-07')
        args = dict(rules=[rule], audit=dict(row=0, rule=0))
        ledger = self.check(**args)['audit']
        self.assertEqual((ledger['gross'], ledger['refund'], ledger['paid']), ('0.015', '0.003', '0.012'))
        self.assertEqual((ledger['due'], ledger['unpaid'], ledger['overdue'], ledger['reason']), (None,) * 4)
        self.put(dict(rows=[dict(ID='K', CCY='USD', Paid=40, Total=150, Planned=100, Due='2026-07-06'),
                            dict(ID='K', CCY='USD', Paid=10, Planned=50, Due='2026-07-15')]), task='schedule')
        rule['grace_days'] = 2
        plan = self.check(task='schedule', **args)['audit']
        self.assertEqual((plan['gross'], plan['due'], plan['unpaid'], plan['overdue'], plan['reason']),
                         ('50', '100', '60', '0', None))
        self.assertEqual(plan['entries'][0]['deadline'], '2026-07-08')
        self.assertEqual(plan['entries'][1]['balance'], '40')
        args['audit']['view'] = 'allocations'
        self.assertEqual(self.check(task='schedule', **args)['audit']['entries'],
                         [dict(payment_row=0, plan_row=0, amount='40'), dict(payment_row=1, plan_row=1, amount='10')])

    def test_audit_single_amount_schedule_keeps_dated_settlements_in_due_total(self):
        self.put(dict(rows=[dict(ID='K', CCY='USD', Paid=70, Total=150, Due='2026-06-30', Status='Paid'),
                            dict(ID='K', CCY='USD', Paid=30, Due='2026-07-07', Status='Overdue'),
                            dict(ID='K', CCY='USD', Paid=50, Due='2026-07-15', Status='Upcoming')]))
        rule = dict(type='installments', column='Total', contract='ID', payment='Paid', as_of='2026-07-07')
        ledger = self.check(rules=[rule], audit=dict(row=0, rule=0))['audit']
        self.assertEqual((ledger['paid'], ledger['due'], ledger['unpaid'], ledger['overdue']),
                         ('70', '100', '30', '30'))
        self.assertEqual([r['allocated'] for r in ledger['entries']], ['70', '0', '0'])
        mismatch = [dict(row=0, field='Total', value=151)]
        selected = self.check(rules=[rule], changes=mismatch, audit=dict(row=2, rule=0))['audit']
        self.assertEqual((ledger['reason'], selected['reason']), ('overdue', 'coverage'))

    def test_optional_ledger_columns_do_not_change_legacy_installments_or_silently_guess_dates(self):
        rows = [dict(ID='A', CCY='USD', Paid=100, Total=100, Plan=100, Due='2026-07-02',
                     Date='2026-07-07', Refund=0),
                dict(ID='A', CCY='USD', Paid=-20, Date='2026-07-08', Refund=-20)]
        self.put(dict(mode='rows', columns=list(rows[0]), rows=rows))
        base = dict(type='installments', column='Total', contract='ID', payment='Paid', due='Due',
                    allocation='fifo', planned='Plan', as_of='2026-07-07')

        def issues(edit=None, **options):
            result = self.check(code='business', rules=[dict(base, **options)],
                                changes=[dict(row=1, field=k, value=v) for k, v in (edit or {}).items()])
            return [(r['row'], x['en']) for r in result['rows'] for x in r['issues'] if x['code'] == 'business']

        self.assertIn('nonnegative payment', issues()[0][1])
        self.assertEqual(issues(payment_date='Date'), [])
        self.assertIn('unpaid balance', issues(payment_date='Date', as_of='2026-07-08')[0][1])
        self.assertIn('cannot both be deducted', issues(refund='Refund')[0][1])
        self.assertIn('unpaid balance', issues(dict(Paid=''), refund='Refund')[0][1])
        self.assertIn('Cannot verify', issues(refund='Missing')[0][1])
        self.assertEqual(issues(dict(Paid='', Refund=20), refund='Refund', payment_date='Date'), [])

    def test_late_refund_recomputes_first_page_on_date_or_amount_edit_and_save(self):
        columns = ['合同号', '币种', '付款金额', '合同总额', '应付金额', '到期日期', '支付日期', '退款金额']
        rows = [dict(合同号='A', 币种='CNY', 合同总额=100, 应付金额=100, 到期日期='2026-07-03',
                     付款金额={'value': 100}, 支付日期={'value': '2026-06-30'})]
        rows.extend(dict(合同号=str(i), 币种='CNY', 合同总额=5, 应付金额=5, 到期日期='2026-07-01',
                         付款金额=5, 支付日期='2026-06-29') for i in range(201))
        rows.append(dict(合同号='A', 币种='RMB', 退款金额={'value': 50}, 支付日期={'value': '2026-07-08'}))
        self.put(dict(mode='rows', columns=columns, rows=rows))
        rule = dict(type='installments', column='合同总额', contract='合同号', payment='付款金额',
                    as_of='2026-07-07', planned='应付金额', due='到期日期', allocation='fifo',
                    payment_date='支付日期', refund='退款金额')
        self.assertEqual(self.check(rules=[rule])['total'], 0)
        move = dict(row=202, field='支付日期', value='2026-07-07')
        amended = self.check(rules=[rule], changes=[move], code='business', limit=1)
        self.assertEqual([r['row'] for r in amended['rows']], [0])
        self.assertIn('欠付', amended['rows'][0]['issues'][0]['zh'])
        increase = dict(row=202, field='退款金额', value='-100.01')
        deficit = self.check(rules=[rule], changes=[move, increase], code='business')
        self.assertEqual([r['row'] for r in deficit['rows']], [202])
        self.assertIn('超过累计付款', deficit['rows'][0]['issues'][0]['zh'])
        self.assertEqual(self.check(rules=[rule])['total'], 0)
        self.revise(changes=[move])
        self.assertEqual(self.check(version=1, rules=[rule], code='business')['rows'], amended['rows'])
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_fifo_separate_receipt_recomputes_an_earlier_page_without_inventing_missing_values(self):
        columns = ['Contract No', 'Currency', 'Payment Amount', 'Contract Total', 'Amount Due', 'Due Date']
        rule = dict(type='installments', column=columns[3], contract=columns[0], payment=columns[2],
                    as_of='2026-07-07', planned=columns[4], due=columns[5], allocation='fifo')
        rows = [{'Contract No': 'A', 'Currency': {'value': 'USD'}, 'Contract Total': 100,
                 'Amount Due': {'value': 60}, 'Due Date': {'value': '2026-06-30'}},
                {'Contract No': 'A', 'Currency': 'USD', 'Amount Due': 40, 'Due Date': '2026-07-01'}]
        rows.extend({'Contract No': str(n), 'Currency': 'USD', 'Contract Total': 5,
                     'Payment Amount': 5, 'Amount Due': 5, 'Due Date': '2026-07-01'} for n in range(300))
        rows.append({'Contract No': {'value': 'A'}, 'Currency': 'USD', 'Payment Amount': {'value': 65}})
        self.put(dict(mode='rows', columns=columns, rows=rows))
        page = self.check(rules=[rule])
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['rows'][0]['row'], 1)
        self.assertIn('unpaid balance', page['rows'][0]['issues'][0]['en'])
        edit = dict(row=302, field='Payment Amount', value=100)
        self.assertEqual(self.check(rules=[rule], changes=[edit], code='business')['total'], 0)
        reopened = self.check(rules=[rule], changes=[dict(edit, value=10)], code='business')
        self.assertEqual([r['row'] for r in reopened['rows']], [0, 1])
        self.assertEqual(self.check(rules=[rule], code='missing')['total'], 0)
        self.revise(changes=[edit])
        self.assertEqual(self.check(version=1, rules=[rule], code='business')['total'], 0)

    def test_cutoff_advances_cache_and_explicit_binding_resolves_ambiguous_columns(self):
        row = dict(合同='A', 币种='JPY', 实付='', 合同总额=100, 计划额=100, 到期日='2026-06-30', 到期日期='2026-07-01')
        self.put(dict(mode='rows', columns=list(row), rows=[row]))
        rule = dict(type='installments', column='合同总额', contract='合同', payment='实付')
        for extra in ({}, {'due': 'missing'}):
            page = self.check(code='business', rules=[dict(rule, **extra)])
            self.assertIn('无法确认', page['rows'][0]['issues'][-1]['zh'])
        rule['due'] = '到期日'
        with patch('backend.quality_rules.date') as clock:
            clock.today.return_value = date(2026, 6, 29)
            self.assertEqual(self.check(code='business', rules=[rule])['total'], 0)
            clock.today.return_value = date(2026, 6, 30)
            page = self.check(code='business', rules=[rule])
            self.assertIn('欠付', page['rows'][0]['issues'][-1]['zh'])
        self.assertEqual(self.check(code='business', rules=[dict(rule, as_of='2026-06-29')])['total'], 0)

    def test_interleaved_contracts_currency_isolation_paging_cache_and_drafts(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        columns = ['Contract No', 'CCY', 'Paid', 'Contract Total']
        rows = [dict(zip(columns, entry[:4], strict=True)) for entry in cases['contracts']]
        self.put(dict(mode='rows', columns=columns, rows=rows))
        rule = dict(type='installments', column=columns[3], contract=columns[0], payment=columns[2])
        expected = [(i, cases['messages'][entry[4]]) for i, entry in enumerate(cases['contracts']) if entry[4]]
        for offset in (0, 2, 4, 6, 0):
            result = self.check(code='business', rules=[rule], offset=offset, limit=2)
            self.assertEqual(result['total'], len(expected))
            actual = []
            for item in result['rows']:
                issue, = (issue for issue in item['issues'] if issue['code'] == 'business')
                actual.append((item['row'], [issue['zh'], issue['en']]))
            self.assertEqual(actual, expected[offset:offset + 2])
        # USD is short by 20, EUR over by 20. Summing the two would conceal both.
        result = self.check(code='business', rules=[rule], changes=[dict(row=1, field='Paid', value=70)])
        self.assertEqual([r['row'] for r in result['rows']], [i for i, _ in expected if i != 5])
        self.assertEqual(self.check(code='business', rules=[rule])['total'], len(expected))
        self.assertEqual([r['row'] for r in self.check(code='missing', rules=[rule])['rows']], [16])
        required = dict(type='required', column=columns[3])
        self.assertIn(3, [r['row'] for r in self.check(code='business', rules=[rule, required])['rows']])
        with patch('backend.quality_rules._MAX_INSTALLMENT_GROUPS', 1):
            limited = self.check(status=413, rules=[dict(rule, tolerance=0.001)])
            self.assertIn('Split the file', limited['detail'])
        self.put(dict(mode='rows', rows=[{'Contract No': '1', 'CCY': 'USD', 'Paid': 100}]), task='missing')
        missing = self.check(task='missing', code='business', rules=[rule])
        self.assertEqual(missing['rows'][0]['issues'][0]['en'], cases['messages']['total'][1])

    def test_financial_rules_allow_percentage_discounts_and_classify_tax_difference(self):
        rules = [dict(type='discount', base='Original', discount='折扣额', column='Net'),
                 dict(type='tax', base='Net', rate='Rate', column='Tax Amount')]
        rows = [dict(Original=20, 折扣额='50%', Net=10, Rate='13%', CCY='CNY', **{'Tax Amount': tax})
                for tax in (1.3, 1.29, 1.32)]
        self.put(dict(mode='rows', rows=rows))
        result = self.check(rules=rules)
        self.assertEqual([row['row'] for row in result['rows']], [1, 2])
        self.assertIn('尾差', result['rows'][0]['issues'][0]['zh'])
        self.assertIn('Tax exceeds', result['rows'][1]['issues'][0]['en'])
        self.assertEqual(self.check(rules=[rules[0], dict(rules[1], tolerance=0.01)])['total'], 1)

    def test_filtered_summary_checks_still_include_off_page_details(self):
        rows = [{'Line': str(i), 'Value': 1} for i in range(200)]
        rows.extend([{'Line': 'Subtotal', 'Value': '201'}, {'Line': 'Total', 'Value': '201'}])
        self.put(dict(mode='rows', rows=rows))
        rules = [dict(type='subtotal', label='Line', column='Value', total='Total', subtotal='Subtotal')]
        result = self.check(code='business', rules=rules, offset=1, limit=1)
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['rows'][0]['row'], 201)
        updated = self.check(code='business', rules=rules, changes=[dict(row=5, field='Value', value=2)])
        self.assertEqual((updated['total'], updated['pending']), (0, 1))

    def test_wide_and_sparse_tables_keep_matched_issue_in_a_bounded_list(self):
        headers = [f'Field {i}*' for i in range(2500)] + ['Price']
        self.put(dict(mode='rows', columns=headers, rows=[{}, {'Price': 'bad'}, {'Price': 'bad'}]))
        result = self.check(code='amount', offset=1)
        self.assertEqual(result['total'], 2)
        record = result['rows'][0]
        self.assertTrue(record['truncated'])
        self.assertEqual(len(record['issues']), 20)
        self.assertIn(dict(code='amount', column='Price'), record['issues'])
        copy = self.check(code='duplicate')['rows'][0]
        self.assertIn(dict(code='duplicate', column='', matchRow=1), copy['issues'])
        self.assertEqual(self.check(code='empty')['total'], 1)

    def test_read_consistency_if_a_revision_commits_while_checking(self):
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql('PRAGMA journal_mode=WAL').scalar(), 'wal')
        self.put(dict(mode='rows', rows=[{'Amount': 1}]))
        original = result_pages.iter_rows

        def change_after_shape(*args):
            with self.factory() as writer:
                item = dict(task_id='sample', version=0, changes=[dict(row=0, field='Amount', value='bad')])
                result_revisions.apply(writer, {'items': [item]})
            return original(*args)

        with patch.object(result_pages, 'iter_rows', side_effect=change_after_shape):
            reply = self.check()
        self.assertEqual((reply['version'], reply['pending']), (0, 0))
        self.check(status=409)
        self.assertEqual(self.check(version=1)['pending'], 1)

    def test_page_size_config_and_private_error_responses(self):
        self.put(dict(mode='rows', rows=[{'Name': str(i)} for i in range(110)]))
        for value, size in [('5', 5), ('50', 50), ('21', 21), ('4', 10), ('51', 10), ('05', 10),
                            (' 20', 10), ('1e1', 10), ('', 10), ('+20', 10)]:
            with self.subTest(value=value), patch.dict(os.environ, A23_QUALITY_PAGE_SIZE=value):
                self.assertEqual(self.check()['limit'], size)
                self.assertEqual(self.check(limit=100)['limit'], 100)
        with api_client(self.app, authenticated=False) as guest:
            self.assertEqual(guest.post('/task/sample/result/quality', json={'version': 0}).status_code, 401)
        for body in ({}, [], {'version': 0, 'extra': 'private'}, {'version': True}, {'version': -1}):
            reply = self.client.post('/task/sample/result/quality', json=body)
            self.assertEqual(reply.status_code, 400)
            self.assertNotIn('private', reply.text)
            self.assertEqual(reply.headers['cache-control'], 'private, no-store')
        for bad in (dict(offset=-1), dict(offset=True), dict(limit=False), dict(limit=0), dict(limit=101),
                    dict(pending_only='false'), dict(code='unknown'), dict(code={}), dict(rules_key='?'),
                    dict(changes=None), dict(changes=[dict(row=110, field='Name', value='private')]),
                    dict(changes=[dict(row=0, field='other', value=1)]), dict(review_delta={'confirmed': [True]}),
                    dict(review_delta={'confirmed': [0], 'pending': [0]}), dict(review_delta={'cleared': [110]}),
                    dict(review_delta={'pending': [1, 1]}), dict(rules=[dict(type='bogus', column='private')])):
            with self.subTest(bad=bad):
                self.assertNotIn('private', str(self.check(status=400, **bad)))
        with patch.object(result_revisions, '_MAX_BYTES', 16):
            self.check(status=413, code='missing')
        self.check(task='missing', status=404)
        self.put({}, 'active', 'processing')
        self.check(task='active', status=409)
        self.put('{private', 'broken')
        self.check(task='broken', status=409)
        with patch.object(result_pages, 'iter_rows', side_effect=OperationalError('private', {}, Exception('private'))):
            reply = self.check(status=503)
            self.assertEqual(reply, {'detail': result_quality._FAILED})

    def test_private_request_errors_and_revision_limits(self):
        self.put(dict(mode='rows', rows=[{'Name': 'Original', 'Age': 20}]))
        url = '/task/sample/result/quality'
        for body in (b'{"version":0,"secret":"private', b'\xffprivate',
                     b'{"version":0,"changes":[{"row":0,"field":"Name","value":1e900}]}'):
            response = self.client.post(url, content=body, headers={'Content-Type': 'application/json'})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('private', response.text)
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
        edit = dict(row=0, field='Name', value='private')
        self.check(status=400, changes=[edit, edit])
        self.check(status=400, changes=[dict(edit, value='x' * 32768)])
        with patch.dict(os.environ, A23_REVISION_MAX_CHANGES='1'):
            self.check(status=413, changes=[edit, dict(edit, field='Age')])
        self.assertEqual(self.check(review_delta={})['total'], 0)

    def test_json1_unavailable_uses_the_existing_legacy_fallback(self):
        self.put(dict(mode='rows', rows=[{'Price': {'value': -1}}, {'Price': -1}]))

        def no_json1(conn, cursor, statement, params, context, many):
            if 'json_each(' in statement or 'json_extract(' in statement:
                raise OperationalError(statement, params, Exception('no such function: json_extract'))

        event.listen(self.engine, 'before_cursor_execute', no_json1)
        self.addCleanup(event.remove, self.engine, 'before_cursor_execute', no_json1)
        self.assertEqual(self.check()['rows'][0]['issues'][0]['matchRow'], 0)
