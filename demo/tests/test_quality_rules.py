"""Offline business-rule checks for streamed rows and vertical field results."""
from copy import deepcopy
from datetime import date, timedelta
from decimal import localcontext
import hashlib
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend import finance, quality_rules
from backend.quality_rules import compile_rules


_ORDER = [
    dict(type='required', column='Client'),
    dict(type='range', column='Units', min=0, max=10),
    dict(type='sum', column='Paid', parts=['Base', 'Tax'], tolerance=0.01),
    dict(type='date', column='When', format='YYYY-MM-DD'),
    dict(type='regex', column='Reference', pattern=r'^[A-Z]{2}\d{4}$'),
]
_TOTAL = dict(type='subtotal', column='Paid', label='Item', subtotal='Sub', total='All')


def _regex(pattern):
    return dict(type='regex', column='Code', pattern=pattern)


# Append a version on a calculation change. Each pin covers the frozen
# inputs, declared results digest and full server-only audit (including
# transaction dates and allocation links). Changing the fixture and its
# results digest together cannot silently bless new math under the old ID.
_ENGINE_PINS = {
    '1.0.0': '26e7ac4eecef79fe6e36de8f0d8a5cbdd4639ba1997e8b4e7247017c4edd6756',
    '1.0.1': '53d2992dd12ce6ab34ff6dca5426c85eb103d5f53a95edc4219aad694e89acbd',
    '1.1.0': '6281b492032ac153f529da73d08c24fa1e48ddc0ff15eab2f6fd0332dfa2bd94',
    '1.2.0': 'f4c9bf9c564e0ec1a0cedad7dd470a8cafd7892c7ced6ccf18dc2e4ed26ea423',
    '1.3.0': '73d78fb2e708985ac1431089051292f904a69cb353fed0c3a59f2afc32b5cafa',
}
# Pin additional coverage separately so expanding the ledger cannot silently
# replace the original amounts, schedule or audit for this same engine.
_MIXED_PINS = {
    '1.0.0': '8acc4b27fbe713f46e796cbfce7c216c4f3dce9308ea385d68f065cc0db82cea',
    '1.0.1': '6b4aedcc0a962a2114cde0084cecfc32a0dbf629665028c308c5dc734d8531f2',
    '1.1.0': '305a2d618080ec09e7de3620c8c4af43c14286095913228f3191e884669ef63b',
    '1.2.0': '3b514900102521ca5303814bd590b4c84ce78c18d94f872953e3332f60612519',
    '1.3.0': 'aec7767eda7452a4df7916df57c3ca7e7cbf664a27c0ea248921aba9e0772f42',
}
_REVERSAL_PINS = {
    '1.0.1': 'b6562f91193f7ca3cec720b0ee8959816287de2424285f152c02b086fdea4309',
    '1.1.0': '41c28ea516885193dadd5071b0e856e18f2b21300d5c253ad811723b90aa24e8',
    '1.2.0': '10887d84bb5d8f23cdce6fa8ce29afaa6ef9dacd7e15ef253b27e09d22b1ad18',
    '1.3.0': '476e3ca57e88de0551b33611e2757b98e01e046d5f7ee769684f4c78ae1d4944',
}

_TARGETED_PINS = {
    '1.1.0': 'd8a05b91c28f1235a16cf03d6c576e4b5bc14a41b73ff31e0521cbaf770ba0b0',
    '1.2.0': '2c8d2c551223e927c46863e810d17438156d1f81c93f5c9cc923be72dae14ce3',
    '1.3.0': '56f09253e0374579527359a1fd2ee911ab1360de6ee61ad84ae883dbe32db567',
}

_SPLIT_PINS = {
    '1.2.0': '3d11a6bdb550336746f9edfd28c037d042f86a4fe78b990271fb6ba48b5d285f',
    '1.3.0': 'e3652a1abffc886dee2274bae5eb65f46d5c9054e831d976e1a4127ce04f8a54',
}

_EXACT_PINS = {
    '1.3.0': '884bf9142fa3e687c9154e5fa5af63d79b619d63de46c5c6db1a0de188dc0c9c',
}


def _sha256(value):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _financial_vectors(cases, vectors=None):
    """Identical vectors are evaluated by the shipped JS in local_autoconfig_ui.cjs."""
    if vectors is None:
        vectors = cases
    messages = {tuple(pair): key for key, pair in cases['messages'].items()}

    def verdict(findings):
        if not findings:
            return None
        if len(findings) == 1:
            item = findings[0]
            return messages.get((item['zh'], item['en']), item)
        return findings

    expected, actual = {'engine_version': cases['engine_version']}, {'engine_version': finance.ENGINE_VERSION}
    for group, amounts in vectors['expected_amounts'].items():
        expected[group], actual[group] = [], []
        for entry, amount in zip(vectors[group], amounts, strict=True):
            kind, unit, base, operand, value, tolerance, reason, *options = entry
            rule = dict(type=kind, column='Result', base='Base', tolerance=tolerance,
                        **dict(zip(('rounding', 'precision'), options)))
            rule['rate' if kind == 'tax' else kind] = 'Delta'
            data = dict(Currency=unit, Base=base, Delta=operand, Result=value)
            evidence = []
            issues = compile_rules([rule]).row(data, line_evidence=evidence)
            expected[group].append([reason, amount])
            actual[group].append([verdict(issues), evidence[0] if evidence else None])

    def findings(rule, rows):
        check = compile_rules([rule])
        check.prepare_installments(rows, set(rows[0]))
        return [verdict(check.row(row)) for row in rows]

    for group in vectors['schedule_rules']:
        rule, rows = _schedule(cases, vectors, group)
        expected[group] = [entry[-1] for entry in vectors[group]]
        actual[group] = findings(rule, rows)
        if group == 'interleaved':
            # Recompute from scratch for each single change. JS uses its
            # incremental index, so a stale warning affects the shared hash.
            expected['edits'], actual['edits'] = [], []
            for index, patch, issues in vectors['edits']:
                edited = rows.copy()
                edited[index] = {**edited[index], **patch}
                expected['edits'].append(issues)
                actual['edits'].append([[i, issue] for i, issue in enumerate(findings(rule, edited)) if issue])
    return expected, actual


def _schedule(cases, vectors, group):
    rule = dict(type='installments', contract='ID', payment='Paid', column='Total', **vectors['schedule_rules'][group])
    columns = cases['audit']['columns'][:len(vectors[group][0]) - 1]
    return rule, [dict(zip(columns, entry[:-1], strict=True)) for entry in vectors[group]]


def _mixed_audits(cases):
    """Check the exact ledger totals and FIFO coordinates even across page boundaries."""
    mixed = cases['mixed']
    rule, rows = _schedule(cases, mixed, 'interleaved')
    check = compile_rules([rule])
    totals = ('row', 'currency', 'gross', 'refund', 'paid', 'due', 'unpaid', 'overdue', 'reason')
    for case in mixed['audits']:
        anchor = case['row']
        result = {}
        for view, field in (('entries', 'rows'), ('allocations', 'allocations')):
            result[field] = []
            for offset in range(0, len(case[field]), 2):
                report = quality_rules.installment_audit(
                    dict(rule=0, row=anchor, view=view), check, set(rows[0]), rows[anchor], rows, offset, 2)
                if 'currency' not in result:
                    result.update({k: report[k] for k in totals})
                if report['total'] != len(case[field]) or any(report[k] != result[k] for k in totals):
                    result[f'{view}[{offset}]'] = {k: report[k] for k in (*totals, 'total')}
                for item in report['entries']:
                    result[field].append(item['row'] if field == 'rows' else
                                         [item['payment_row'], item['plan_row'], item['amount']])
        yield result


def _reversal_vectors(cases):
    """Replay cumulative edits and a rollback, rechecking every payment link."""
    case = cases['reversal']
    rows = [dict(zip(case['columns'], values, strict=True)) for values in case['rows']]
    history = []
    messages = {tuple(pair): key for key, pair in cases['messages'].items()}
    expected = dict(engine_version=cases['engine_version'], steps=[])
    actual = dict(engine_version=finance.ENGINE_VERSION, steps=[])
    audits, results = [], []
    for step in case['steps']:
        if 'change' in step:
            row, key, value = step['change']
            rows = rows.copy()
            rows[row] = {**rows[row], key: value}
        elif 'rollback' in step:
            rows = history[step['rollback']]
        history.append(rows)
        check = compile_rules([case['rule']])
        check.prepare_installments(rows, set(case['columns']))
        expected['steps'].append(step['issues'])
        actual['steps'].append([[i, messages.get((issue['zh'], issue['en']), issue)]
                                for i, row in enumerate(rows) for issue in check.row(row)])
        report = quality_rules.installment_audit(dict(rule=0, row=0, view='allocations'), check,
                                                  set(case['columns']), rows[0], rows, 0, 10)
        totals = ('gross', 'refund', 'paid', 'due', 'unpaid', 'overdue', 'reason')
        audits.append({k: step[k] for k in (*totals, 'allocations')})
        links = [[item['payment_row'], item['plan_row'], item['amount']] for item in report['entries']]
        results.append(dict({k: report[k] for k in totals}, allocations=links))
    # The UI computes installment findings locally. Receipt links come from
    # the server and are checked separately against the same fixture by Edge.
    expected['results_sha256'], actual['results_sha256'] = case['results_sha256'], _sha256(actual)
    expected['audits'], actual['audits'] = audits, results
    expected['pin'] = _REVERSAL_PINS.get(finance.ENGINE_VERSION, '<unregistered engine_version>')
    actual['pin'] = _sha256(dict(engine_version=cases['engine_version'], reversal=case))
    return expected, actual


def _targeted_vectors(cases, group='targeted'):
    case = cases[group]
    rows = [dict(zip(case['columns'], values, strict=True)) for values in case['rows']]
    messages = {tuple(pair): key for key, pair in cases['messages'].items()}
    expected = dict(engine_version=cases['engine_version'], steps=[])
    actual = dict(engine_version=finance.ENGINE_VERSION, steps=[])
    for row, edit, findings in [(0, {}, []), *case['edits']]:
        edited = rows.copy()
        edited[row] = {**rows[row], **edit}
        rules = compile_rules([case['rule']])
        rules.prepare_installments(edited, set(edited[0]))
        expected['steps'].append(findings)
        actual['steps'].append([[i, messages.get((issue['zh'], issue['en']), issue)]
                                for i, data in enumerate(edited) for issue in rules.row(data)])
    expected['results_sha256'], actual['results_sha256'] = case['results_sha256'], _sha256(actual)
    # The file-level oracle pins each receipt and original refund coordinate,
    # even if the contract total is unchanged by switching the refund target.
    rules = compile_rules([case['rule']])
    for view in ('entries', 'allocations'):
        detail = quality_rules.installment_audit(dict(rule=0, row=0, view=view), rules, set(rows[0]),
                                                  rows[0], rows, 0, 10)
        for key in ('gross', 'refund', 'paid'):
            expected[key], actual[key] = case[key], detail[key]
        if view == 'entries' and group in ('split', 'exact'):
            expected['splits'] = case['splits']
            actual['splits'] = [[r['row'], p['payment_row'], p['payment_id'], p['amount'], p['before'], p['after']]
                                for r in detail['entries'] for p in r.get('refund_splits', ())]
            expected['requested'] = [s[3] if group == 'exact' else None for s in case['splits']]
            actual['requested'] = [p.get('requested') for r in detail['entries'] for p in r.get('refund_splits', ())]
        elif view == 'entries':
            expected['refunds'] = case['refunds']
            actual['refunds'] = [[r['row'], r['refund_payment_row'], r['refund_ref']]
                                 for r in detail['entries'] if r.get('refund_ref')]
        else:
            expected['links'] = case['links']
            actual['links'] = [[r['payment_row'], r['plan_row'], r['amount'], r.get('payment_id')]
                               for r in detail['entries']]
    pins = {'split': _SPLIT_PINS, 'targeted': _TARGETED_PINS, 'exact': _EXACT_PINS}[group]
    expected['pin'] = pins.get(finance.ENGINE_VERSION, '<unregistered engine_version>')
    actual['pin'] = _sha256({'engine_version': cases['engine_version'], group: case})
    return expected, actual


def _differences(before, after, path=''):
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            yield from _differences(before.get(key, '<missing>'), after.get(key, '<missing>'), f'{path}.{key}')
    elif isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            yield f'{path}.length: {len(before)} -> {len(after)}'
        for i, (a, b) in enumerate(zip(before, after)):
            yield from _differences(a, b, f'{path}[{i}]')
    elif type(before) is not type(after) or before != after:
        yield f'{path}: {before!r} -> {after!r}'


def _verify_engine(cases):
    expected, actual = _financial_vectors(cases)
    expected['results_sha256'], actual['results_sha256'] = cases['results_sha256'], _sha256(actual)
    # Audit is computed by the server only. Keep it out of the shared JS hash.
    audit = cases['audit']
    rows = [dict(zip(audit['columns'], values, strict=True)) for values in audit['rows']]
    check = compile_rules([audit['rule']])
    for view, key in [('entries', 'expected'), ('allocations', 'allocations')]:
        report = quality_rules.installment_audit(dict(rule=0, row=0, view=view), check,
                                                  set(audit['columns']), rows[0], rows, 0, 10)
        expected[key] = audit[key]
        actual[key] = report if view == 'entries' else report['entries']

    expected['pin'] = _ENGINE_PINS.get(finance.ENGINE_VERSION, '<unregistered engine_version>')
    actual['pin'] = _sha256({key: value for key, value in cases.items()
                             if key not in ('messages', 'legacy_review', 'mixed', 'reversal', 'targeted', 'split', 'exact')})
    mixed = cases['mixed']
    before, after = _financial_vectors(cases, mixed)
    before['results_sha256'], after['results_sha256'] = mixed['results_sha256'], _sha256(after)
    before['audits'], after['audits'] = mixed['audits'], list(_mixed_audits(cases))
    before['pin'] = _MIXED_PINS.get(finance.ENGINE_VERSION, '<unregistered engine_version>')
    after['pin'] = _sha256(dict(engine_version=cases['engine_version'], mixed=mixed))
    expected['mixed'], actual['mixed'] = before, after
    expected['reversal'], actual['reversal'] = _reversal_vectors(cases)
    expected['targeted'], actual['targeted'] = _targeted_vectors(cases)
    expected['split'], actual['split'] = _targeted_vectors(cases, 'split')
    expected['exact'], actual['exact'] = _targeted_vectors(cases, 'exact')
    changes = list(_differences(expected, actual, 'golden'))
    if changes:
        raise AssertionError('Finance engine drift. Review differences, bump ENGINE_VERSION and append a new '
                             'golden baseline for changed calculations.\n' + '\n'.join(changes))


class QualityRuleTests(unittest.TestCase):
    def test_finance_engine_golden_fingerprint(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        _verify_engine(cases)
        # The standalone offline gate has no Node dependency. The UI suite
        # additionally executes this page and reproduces the same result hash.
        html = (Path(__file__).parents[1] / 'demo.html').read_text(encoding='utf8')
        versions = re.findall(r'''^\s*const\s+engineVersion\s*=\s*["']([^"']+)["']''', html, re.MULTILINE)
        self.assertEqual(versions, [cases['engine_version']], 'businessRules.engineVersion drift')

    def test_finance_drift_reports_in_tolerance_amounts_audit_and_stale_version(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        with patch.object(finance, 'ENGINE_VERSION', 'unreleased'):
            with self.assertRaisesRegex(AssertionError, 'unregistered engine_version'):
                _verify_engine(cases)
        # A silent calculation change with untouched inputs and version.
        with patch.dict(finance._PLACES, JPY=2):
            with self.assertRaisesRegex(AssertionError, r'precision\[0\]\[1\].*JPY 12\.5'):
                _verify_engine(cases)
        cases['lines'][4][2] = '99.95'  # Still within 0.01 tolerance, no warning.
        original_audit = deepcopy(cases['audit'])
        cases['audit']['expected']['entries'][0]['balance'] = '19'
        cases['audit']['allocations'][0]['amount'] = '29'
        with self.assertRaises(AssertionError) as error:
            _verify_engine(cases)
        self.assertNotIn('lines[4][0]', str(error.exception))
        for item in ('lines[4][1]', 'USD 12.99', 'entries[0].balance', 'allocations[0].amount', 'results_sha256'):
            self.assertIn(item, str(error.exception))
        # Even a matching re-generated result hash must not replace the version pin.
        cases['audit'] = original_audit
        cases['expected_amounts']['lines'][4] = 'USD 12.99'
        cases['results_sha256'] = _sha256(_financial_vectors(cases)[1])
        with self.assertRaisesRegex(AssertionError, r'golden\.pin') as error:
            _verify_engine(cases)
        self.assertEqual(str(error.exception).count('golden.'), 1)

    def test_interleaved_contract_drift_pin_and_partial_credit_attribution(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        mixed = cases['mixed']
        # Reducing a refund by one fils leaves this contract overpaid.
        # None of the other contracts or the JPY ledger should move.
        mixed['interleaved'][19][-2] = '-0.001'
        with self.assertRaises(AssertionError) as error:
            _verify_engine(cases)
        diff = str(error.exception)
        self.assertIn('mixed.interleaved[19]', diff)
        self.assertIn('overpaid', diff)
        self.assertIn('mixed.audits[2].paid', diff)
        self.assertIn('mixed.pin', diff)
        self.assertNotIn('golden.pin', diff)
        for i in (0, 1, 3):
            self.assertNotIn(f'mixed.audits[{i}]', diff)

    def test_reversal_drift_reports_wrong_receipt_even_with_unchanged_totals_and_findings(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        cases['reversal']['steps'][4]['allocations'][0][0] = 2  # This payment was fully reversed.
        with self.assertRaises(AssertionError) as error:
            _verify_engine(cases)
        diff = str(error.exception)
        self.assertIn('reversal.audits[4].allocations[0][0]: 2 -> 4', diff)
        self.assertIn('reversal.pin', diff)
        self.assertEqual(diff.count('golden.'), 2)

    def test_split_drift_detects_a_wrong_intermediate_balance_even_with_matching_net(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        cases['split']['splits'][1][-1] = '70.01'
        with self.assertRaises(AssertionError) as error:
            _verify_engine(cases)
        self.assertIn('split.splits[1][5]', str(error.exception))
        self.assertIn('split.pin', str(error.exception))

    def test_explicit_drift_catches_redirection_with_identical_totals(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        cases['exact']['rows'][5][-1] = 'B-02:20.51, =A-01:50.24'
        with self.assertRaises(AssertionError) as error:
            _verify_engine(cases)
        self.assertIn('exact.splits[0][3]', str(error.exception))
        self.assertIn('exact.requested[0]', str(error.exception))
        self.assertIn('exact.pin', str(error.exception))

    def test_exact_currency_scale_checks_both_audit_and_quality_without_tolerance(self):
        rule = dict(type='installments', column='Total', payment='Paid', contract='ID', planned='Plan',
                    due='Due', allocation='fifo', payment_id='Receipt', refund_ref='Ref', tolerance=1)
        self.assertInvalid([dict(rule, precision={'KWD': 5})])
        self.assertInvalid([dict(rule, precision={'rmb': 2, 'CNY': 3})])
        for unit, precision, places, refs, reason in (
                ('JPY', {}, 0, 'A:1, B:2', None),
                ('KRW', {}, 0, 'A:1.0, B:2', 'refund_precision'),
                ('USD', {}, 2, 'A=1.01, B=1.99', None),
                ('USD', {}, 2, 'A=1.01, B=1.98', 'refund_sum'),
                ('KWD', {}, 3, 'A=1.001;B=1.999', None),
                ('BHD', {}, 3, 'A=1.0001;B=1.9999', 'refund_precision'),
                ('JPY', {'jpy': 4}, 4, 'A:1.0001, B:1.9999', None),
                ('KWD', {'KWD': 0}, 0, 'A:1.001, B:1.999', 'refund_precision')):
            with self.subTest(unit=unit, refs=refs, precision=precision):
                rows = [dict(ID='X', CCY=unit, Paid=paid, Receipt=key, Ref=ref, Plan=plan, Due=due, Total=plan)
                        for paid, key, ref, plan, due in ((3, 'A', '', 3, '2024-01-02'), (3, 'B', '', '', ''),
                                                          (-3, '', refs, '', ''))]
                check = compile_rules([dict(rule, as_of='2025-01-01', precision=precision)])
                check.prepare_installments(rows, set(rows[0]))
                findings = [(i, issue['zh'], issue['en']) for i, data in enumerate(rows) for issue in check.row(data)]
                self.assertEqual(findings, [(2, *finance.MESSAGES[reason])] if reason else [])
                detail = quality_rules.installment_audit(dict(row=2, rule=0), check, set(rows[0]), rows[2], rows, 0, 3)
                self.assertEqual(detail['reason'], reason)
                if not reason:
                    self.assertEqual(detail['refund_precision'], places)
                    self.assertEqual(detail['paid'], '3')

    def test_targeted_reference_drift_and_unsafe_rule_bindings(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        cases['targeted']['refunds'][0][1] = 3
        with self.assertRaises(AssertionError) as error:
            _verify_engine(cases)
        self.assertIn('targeted.refunds[0][1]: 3 -> 2', str(error.exception))
        self.assertIn('targeted.pin', str(error.exception))
        rule = cases['targeted']['rule']
        for bad in (dict(rule, allocation='direct'), dict(rule, refund_ref='Receipt'),
                    dict(rule, refund_ref='Paid'), dict(rule, payment_id='  '),
                    *(dict((k, v) for k, v in rule.items() if k != key) for key in ('payment_id', 'refund_ref'))):
            with self.subTest(bad=bad), self.assertRaises(HTTPException) as exc:
                compile_rules([bad])
            self.assertEqual(exc.exception.status_code, 400)

    def test_financial_golden_rows_and_bilingual_messages_match_vertical_results(self):
        cases = json.loads(Path(__file__).with_name('finance_cases.json').read_text(encoding='utf8'))
        with localcontext() as context:
            context.prec = 6
            for kind, ccy, base, operand, result, tolerance, reason, *options in cases['lines'] + cases['precision']:
                with self.subTest(kind=kind, currency=ccy, value=operand, result=result):
                    second = 'rate' if kind == 'tax' else kind
                    rule = dict(type=kind, column='Result', base='Base', tolerance=tolerance, **{second: 'Delta'})
                    if options:
                        rule['rounding'] = options[0]
                    if len(options) == 2:
                        rule['precision'] = options[1]
                    data = dict(Currency=ccy, Base=base, Delta=operand, Result=result)
                    check = compile_rules([rule])
                    expected = []
                    if reason:
                        zh, en = cases['messages'][reason]
                        expected.append(dict(column='Result', code='business', zh=zh, en=en))
                    self.assertEqual(check.row(data), expected)
                    self.assertEqual(check.fields(data), {'Result': expected} if expected else {})

    def test_currency_evidence_in_headers_and_duplicate_or_missing_operands(self):
        yen = dict(type='tax', base='Base (¥)', rate='Rate', column='Tax (¥)')
        row = {'CCY': 'JPY', 'Base (¥)': 125, 'Rate': '10%', 'Tax (¥)': 13}
        self.assertEqual(compile_rules([yen]).row(row), [])
        self.assertIn('币种', compile_rules([yen]).row(dict(row, CCY='KRW'))[0]['zh'])
        rule = dict(type='refund', base='原额 (USD)', refund='退款 (USD)', column='净额 (USD)')
        data = {'原额 (USD)': '100', '退款 (USD)': -10, '净额 (USD)': 90}
        self.assertEqual(compile_rules([rule]).row(data), [])
        issue, = compile_rules([rule]).row(dict(data, CCY='EUR'))
        self.assertIn('币种', issue['zh'])
        for invalid in (dict(rule, refund=rule['column']), dict(rule, tolerance=-0.01),
                        dict(rule, refund=rule['base']), dict(type='tax', column='T', rate='R'),
                        dict(type='installments', column='T', contract='C', payment='C'),
                        dict(type='discount', base='B', column='D', discount='X', extra=1)):
            self.assertInvalid([invalid])

    def test_reject_unknown_rounding_ambiguous_bindings_and_invalid_cutoffs(self):
        tax = dict(type='tax', column='Tax', base='Base', rate='Rate')
        schedule = dict(type='installments', column='Total', contract='ID', payment='Paid')
        for bad in ('DOWN', 'half_even', [], None):
            self.assertInvalid([dict(tax, rounding=bad)])
        for extra in (dict(as_of='2026-02-29'), dict(as_of='20260101'), dict(due='ID'),
                      dict(planned='Paid'), dict(status='s', due='s'), dict(rounding='HALF_UP')):
            self.assertInvalid([{**schedule, **extra}])

    def test_precision_and_grace_normalization_reject_malformed_or_duplicate_definitions(self):
        tax = dict(type='tax', column='Tax', base='Base', rate='Rate')
        plan = dict(type='installments', column='Total', contract='ID', payment='Paid')
        one, two = compile_rules([dict(tax, precision={'usd': 0, 'rmb': 4}), dict(plan, grace_days=365)]).rules
        self.assertEqual(one['precision'], {'CNY': 4, 'USD': 0})
        self.assertEqual(two['grace_days'], 365)
        many = {'A' + chr(65 + i // 26) + chr(65 + i % 26): 1 for i in range(33)}
        for bad in (None, [], 'USD=2', many, {'Usd': 1, 'USD': 0}, {'rmb': 4, 'CNY': 0},
                    {'US': 2}, {'EUR ': 2}, {'ＵＳＤ': 4}, {'__proto__': 2}):
            self.assertInvalid([dict(tax, precision=bad)])
        many.pop('ABG')
        self.assertEqual(len(compile_rules([dict(tax, precision=many)]).rules[0]['precision']), 32)
        for bad in (-1, 1.5, True, None, '2', [], {}, 366, float('nan'), float('inf')):
            self.assertInvalid([dict(plan, grace_days=bad)])
            self.assertInvalid([dict(tax, precision={'JPY': bad})])
        self.assertInvalid([dict(tax, precision={'USD': 5})])
        self.assertInvalid([dict(plan, precision={})])
        self.assertInvalid([dict(tax, grace_days=0)])
        self.assertInvalid([plan, dict(plan, grace_days=0)])
        self.assertInvalid([tax, dict(tax, precision={})])
        self.assertInvalid([dict(tax, precision={'RMB': 4}), dict(tax, precision={'cny': 4})])

    def test_calendar_and_allocation_defaults_and_strict_import_validation(self):
        plan = dict(type='installments', column='Total', contract='ID', payment='Paid')
        default = dict(plan, grace_mode='calendar', holidays=[], workdays=[], allocation='direct')
        self.assertEqual(compile_rules([plan]).rules, compile_rules([default]).rules)
        self.assertInvalid([plan, default])
        business = dict(plan, grace_mode='business')
        dates = [(date(2028, 1, 1) + timedelta(days=i)).isoformat() for i in range(367)]
        long = dict(business, holidays=dates[:366][::-1])
        self.assertEqual(compile_rules([long]).rules[0]['holidays'], dates[:366])
        self.assertInvalid([long, dict(business, holidays=dates[:366])])
        long = dict(business, workdays=dates[:366][::-1])
        self.assertEqual(compile_rules([long]).rules[0]['workdays'], dates[:366])
        self.assertInvalid([long, dict(business, workdays=dates[:366])])
        self.assertInvalid([dict(business, holidays=dates[:2], workdays=dates[1:3])])
        self.assertInvalid([dict(plan, workdays=dates[:1])])
        self.assertInvalid([dict(plan, holidays=['2028-02-29'])])
        for bad in (None, {}, False, '2028-02-29', dates, ['2028-01-01', '2028-01-01'], ['2027-02-29'],
                    ['2028-2-1'], ['2028-02-01 '], [None], [[]], [1], ['2028-03-01T00:00:00Z']):
            with self.subTest(holidays=str(bad)[:50]):
                self.assertInvalid([dict(business, holidays=bad)])
                self.assertInvalid([dict(business, workdays=bad)])
        for bad in ('week', '', None, [], 1):
            self.assertInvalid([dict(plan, grace_mode=bad)])
            self.assertInvalid([dict(plan, allocation=bad)])
        fifo = dict(plan, allocation='fifo')
        for binding in ({}, {'planned': 'Plan'}, {'due': 'Due'}, {'planned': 'Due', 'due': 'Due'}):
            self.assertInvalid([{**fifo, **binding}])
        self.assertEqual(compile_rules([dict(fifo, planned='Plan', due='Due')]).rules[0]['allocation'], 'fifo')
        for prop in (dict(grace_mode='business'), dict(holidays=[]), dict(workdays=[]), dict(allocation='direct'),
                     dict(payment_date='Date'), dict(refund='Credit')):
            self.assertInvalid([dict(type='required', column='Ref', **prop)])

    def test_fifo_transaction_columns_require_distinct_explicit_bindings(self):
        base = dict(type='installments', column='Total', contract='ID', payment='Paid', due='Due', planned='Plan')
        fifo = dict(base, allocation='fifo')
        for key in ('payment_date', 'refund'):
            self.assertInvalid([dict(base, **{key: 'Extra'})])
            for field in ('', ' ', False, [], 'Due', 'Plan', 'Paid', 'Total', 'ID'):
                self.assertInvalid([dict(fifo, **{key: field})])
        self.assertInvalid([dict(fifo, payment_date='Date', refund=' Date ')])
        columns = {'ID', 'Total', 'Paid', 'Due', 'Plan', 'Payment Date', 'Refund', 'Status'}
        self.assertEqual(finance.schedule_fields(fifo, columns), dict(due='Due', planned='Plan', status='Status'))
        self.assertIsNone(finance.schedule_fields(dict(fifo, refund='Credit'), columns))
        # Bindings can use arbitrary column names, even if an alias also
        # happens to look like an optional status field.
        bound = dict(fifo, payment_date='Payment Date', refund='Status')
        self.assertEqual(finance.schedule_fields(bound, columns),
                         dict(due='Due', planned='Plan', payment_date='Payment Date', refund='Status'))

    def test_business_cutoff_counts_distinct_open_days_after_due_including_check_day(self):
        closed = {date(2028, 2, 29), date(2028, 3, 4), date(2028, 3, 6)}
        opened = {date(2028, 2, 26), date(2028, 3, 1), date(2028, 3, 5)}
        rule = dict(grace_mode='business', holidays=sorted(d.isoformat() for d in closed),
                    workdays=sorted(d.isoformat() for d in opened))
        # Independent forward counting across leap day, a weekend closure,
        # and a Monday holiday. Saturday/Sunday due dates remain unshifted.
        for days in (0, 1, 2, 5, 10):
            for offset in range(15):
                as_of = date(2028, 2, 26) + timedelta(days=offset)
                through = finance.warning_cutoff(as_of, dict(rule, grace_days=days))
                for span in range(21):
                    due = as_of - timedelta(days=span)
                    elapsed = sum(d in opened or (d.weekday() < 5 and d not in closed)
                                  for d in (as_of - timedelta(days=n) for n in range(span)))
                    self.assertEqual(due.toordinal() <= through, elapsed >= days, (due, as_of, days))
                    deadline, _, _ = finance.grace_deadline(due, dict(rule, grace_days=days))
                    self.assertEqual(date.fromisoformat(deadline) <= as_of, elapsed >= days)
        self.assertLess(finance.warning_cutoff(date.min, dict(rule, grace_days=365)), 1)
        self.assertEqual(finance.warning_cutoff(date.max, dict(rule, grace_days=0)), date.max.toordinal())
        self.assertEqual(finance.grace_deadline(date.max, dict(rule, grace_days=0)), ('9999-12-31', [], []))
        for mode in ('calendar', 'business'):
            self.assertIsNone(finance.grace_deadline(date.max, dict(rule, grace_mode=mode, grace_days=1))[0])

    def assertInvalid(self, rules):
        with self.assertRaises(HTTPException) as caught:
            compile_rules(rules)
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(caught.exception.detail, 'Invalid business rules. Check the rule set and try again.')

    def test_order_matches_browser_examples_without_echoing_input(self):
        good = dict(Client={'value': False}, Units=0, Base='¥1,200.10', Tax=0.2, Paid='1200.31',
                    When='2024-02-29', Reference='AB0007')
        bad = dict(good, Client='  ', Units=11, Paid='1200.32', When='2023-02-29',
                   Reference={'value': 'private-code', 'quote': 'private-quote'})
        before = deepcopy((_ORDER, good, bad))
        check = compile_rules(_ORDER)
        self.assertEqual(check.date_columns, {'When'})
        self.assertEqual(check.row(good), [])
        issues = check.row(bad)
        self.assertEqual([issue['column'] for issue in issues], [rule['column'] for rule in _ORDER])
        for issue in issues:
            self.assertEqual(set(issue), {'column', 'code', 'zh', 'en'})
            self.assertEqual(issue['code'], 'business')
            self.assertTrue(issue['zh'] and issue['en'])
        for private in ('private', '1200', '2023', _ORDER[-1]['pattern']):
            self.assertNotIn(private, str(issues))
        self.assertEqual((_ORDER, good, bad), before)

    def test_accounting_negatives_and_exact_percentages_match_browser_rules(self):
        check = compile_rules([dict(type="range", column="Amount", min=-1234.5, max=-1234.5),
                               dict(type="range", column="Rate", min=-0.025, max=-0.025)])
        for amount in ("(1,234.50 €)", "($1,234.50)", "￥(1,234.50)", "（人民币1,234.50元）", "−1234.5 USD"):
            with self.subTest(amount=amount):
                self.assertEqual(check.row(dict(Amount=amount, Rate="（2.50％）")), [])
        for bad in ("$12€", "12万元", "(-1234.5)", "-$-1234.5", "(€-1,234.50)", "1,23.00 €"):
            issues = check.row(dict(Amount=bad, Rate="(-2.50%)"))
            self.assertEqual([issue["column"] for issue in issues], ["Amount", "Rate"])
        with localcontext() as ctx:
            ctx.prec = 3
            self.assertEqual(str(quality_rules._amount("12.34567890123456789%")), "0.1234567890123456789")

    def test_absent_column_once_but_sparse_rows_checked_individually(self):
        columns = frozenset(['Units', 'Client'])
        check = compile_rules(_ORDER + [dict(type='required', column='Missing')])
        first = check.row({'Units': 10}, columns)
        self.assertEqual([i['column'] for i in first], ['Client', 'Missing'])
        self.assertIn('missing from this document', first[-1]['en'])
        self.assertEqual([i['column'] for i in check.row({}, columns)], ['Client'])
        self.assertEqual(check.row({'Client': 0, 'Units': None}, columns), [])
        self.assertEqual(compile_rules([]).row({}), [])

    def test_vertical_sums_use_other_fields_and_attach_missing_to_first_field(self):
        fields = {'Tax': {'value': 0.2}, 'Base': 0.1, 'Paid': 0.3}
        check = compile_rules(_ORDER + [_TOTAL])
        self.assertEqual(list(check.fields(fields)), ['Tax'])
        fields.update(Paid=0.32, Item='Sub')
        issues = check.fields(fields)
        self.assertEqual(issues['Tax'][0]['column'], 'Client')
        self.assertEqual(len(issues['Paid']), 1)
        self.assertEqual(check.fields({}), {})
        self.assertEqual(check.fields(dict(fields, Client=False, Paid=0.31)), {})

    def test_subtotals_span_pages_reset_on_total_and_exclude_summary_rows(self):
        rules = [_ORDER[2], _TOTAL]
        check = compile_rules(rules)
        pages = [
            [('a', '0.1'), ('b', '0.2')],
            [('Sub', '0.3'), ('c', '3'), ('Sub', '3'), ('All', '3.3')],
            [('d', '5'), ('All', '6'), ('All', '0')],
        ]
        errors = []
        for page in pages:
            for item, paid in page:
                data = {'Item': item, 'Paid': paid}
                if item not in ('All', 'Sub'):
                    data.update(Base=paid, Tax=0)
                errors.extend(check.row(data))
        self.assertEqual(len(errors), 2)
        self.assertIn('detail sum', errors[0]['en'])
        self.assertIn('Cannot verify', errors[1]['en'])
        self.assertEqual(compile_rules(rules[::-1]).row({'Item': 'Sub', 'Paid': 0}), errors[1:])

    def test_invalid_detail_affects_only_its_group_and_next_total(self):
        check = compile_rules([dict(_TOTAL, tolerance=0.01)])
        rows = [('a', None), ('b', 'secret-value'), ('Sub', 0), ('c', 0), ('Sub', 0),
                ('All', 0), ('d', 1), ('Sub', 1.01), ('All', 1.02)]
        flagged = {i: issues for i, (item, paid) in enumerate(rows)
                   if (issues := check.row({'Item': item, 'Paid': paid}))}
        self.assertEqual(list(flagged), [2, 5, 8])
        self.assertIn('Cannot verify', flagged[5][0]['en'])
        self.assertNotIn('secret', str(flagged))

    def test_explicit_currency_conflicts_do_not_validate_as_equal_sums(self):
        check = compile_rules([dict(type='sum', column='Gross Amount', parts=['Net Amount', 'Tax Amount'])])
        row = {'Net Amount': '$100', 'Tax Amount': '13 USD', 'Gross Amount': '113', '币种': 'USD'}
        self.assertEqual(check.row(row), [])
        for edit in ({'Tax Amount': '13 EUR'}, {'币种': 'CNY'}, {'Gross Amount': '€113'}):
            issue, = check.row({**row, **edit})
            self.assertIn('币种不一致', issue['zh'])
            self.assertIn('Currencies differ', issue['en'])
        check = compile_rules([dict(type='subtotal', label='Line', column='分期金额', total='All')])
        for label, currency, amount, mixed in [('1', 'CNY', '100.10', False), ('2', 'EUR', '(20.10)', False),
                                               ('All', 'CNY', '80', True), ('3', 'USD', '-20', False),
                                               ('All', 'USD', '($20)', False)]:
            issues = check.row({'Line':label, 'Currency':currency, '分期金额':amount})
            self.assertEqual(bool(issues), mixed)
            if mixed:
                self.assertIn('币种不一致', issues[0]['zh'])

    def test_exact_money_and_inclusive_bounds(self):
        check = compile_rules([dict(type='sum', column='z', parts=['x', 'y'])])
        with localcontext() as context:
            context.prec = 3
            huge = '900719925474099312345678901234567890.01'
            self.assertTrue(check.row(dict(x=huge, y='0.01', z=huge)))
            self.assertFalse(check.row(dict(x=huge, y='0.01', z=huge[:-1] + '2')))
            self.assertFalse(check.row(dict(x='（人民币 １，２３４．５ 元）', y='+USD 1,234.5', z=0)))
            self.assertFalse(check.row(dict(x='1e-324', y='−2e-324', z='-1e-324')))
            self.assertTrue(check.row(dict(x='1e-324', y='−.01', z='-.01')))
            self.assertTrue(check.row(dict(x='', y=0, z=0)))
            self.assertFalse(check.row({}))
            self.assertEqual(context.prec, 3)
        check = compile_rules([dict(type='range', column='x', min=-10, max=0)])
        for value in (-10, '(£ 10)', '-1.0e+1', '−.5', 0, '', None):
            self.assertFalse(check.row({'x': value}), value)
        for value in (False, '1e-325', '1e-324', '10.', '1,23', '(-1)', '0' * 129, 'NaN', 'inf'):
            self.assertTrue(check.row({'x': value}), value)

    def test_date_formats_reject_invalid_dates_and_non_exact_input(self):
        for fmt, good in [('YYYY-MM-DD', '2024-02-29'), ('YYYY/MM/DD', '2024/02/29'),
                          ('YYYY.MM.DD', '2024.02.29'), ('DD/MM/YYYY', '29/02/2024'),
                          ('MM/DD/YYYY', '02/29/2024'), ('YYYYMMDD', '20240229'),
                          ('YYYY年MM月DD日', '2024年02月29日')]:
            check = compile_rules([dict(type='date', column='d', format=fmt)])
            self.assertFalse(check.row({'d': good}), fmt)
            for value in (good.replace('2024', '1900'), good.replace('2024', '0000'),
                          good.replace('02', '2'), good.replace('29', '２９')):
                self.assertTrue(check.row({'d': value}), value)

    def test_pattern_classes_repeats_and_anchors_match_whole_value(self):
        for pattern, good, bad in [
            (r'^[A-Z]{1,3}-?\d+$', 'ABC-012', 'ABCD-12'),
            (r'^[\u4e00-\u9fff]+\s\w+$', '业务 A_9', '业务 A_九'),
            (r'a*a?ab', 'aaab', 'aaabc'),
            (r'[^0-9]+\.txt', 'a.txt', 'a0.txt'),
            (r'[\dA-Z-]{2}\S\D\W', 'A-9x!', 'A- x!'),
            (r'[\[\]\/]+', '[]/', '[]!'),
            (r'.{1,3}', '😀😀😀', 'A\nB'),
            (r'0\.0000\d{1,2}', 1e-6, 1e-7),
            (r'-?0', -0.0, 1.0),
            ('a+', 'a' * 1024, 'a' * 1025),
            ('a*' * 50 + 'b', 'ab', 'a' * 1024),
        ]:
            check = compile_rules([_regex(pattern)])
            self.assertEqual(check.row({'Code': good}), [], pattern)
            self.assertTrue(check.row({'Code': bad}), pattern)

    def test_unsafe_or_malformed_patterns_are_rejected(self):
        for pattern in ['(a+)+$', '(?=x)', '(a|aa)+', 'x|y', r'\1', '[z-a]', '[', '\\', 'a{3,2}',
                        'a{9999}', 'a{1,}', 'a{0}', 'a{1024}b', 'x++', '^$', r'\p{Any}', 'x' * 129,
                        '[a-[', r'[\d-z]', r'[a-\d]', '[]', r'\ubad', 'x\n', '😀' * 65, 7, None]:
            self.assertInvalid([_regex(pattern)])

    def test_work_budget_accumulates_per_request(self):
        with patch.object(quality_rules, '_MAX_PATTERN_WORK', 8):
            check = compile_rules([_regex('a+')])
            self.assertEqual(check.row({'Code': 'aaa'}), [])
            with self.assertRaises(HTTPException) as caught:
                check.row({'Code': 'aaa'})
            self.assertEqual(caught.exception.status_code, 413)
            self.assertEqual(caught.exception.detail, 'The rule check is too complex. Use fewer or simpler patterns.')
            self.assertEqual(compile_rules([_regex('a+')]).row({'Code': 'aaa'}), [])

    def test_strict_validation_no_unexpected_parameters_or_duplicate_rules(self):
        required = _ORDER[0]
        for rule in [None, {}, 1, 'str', [], dict(type=[], column='x'), dict(required, type='unknown'),
                     dict(required, column=' '), dict(required, column='constructor'), dict(required, column='\ud800'),
                     dict(required, custom=True), dict(required, type='range'), dict(_ORDER[1], min=True),
                     dict(_ORDER[1], min=float('nan')), dict(_ORDER[1], max=10**500), dict(_ORDER[1], min=11),
                     dict(_ORDER[2], parts=[]), dict(_ORDER[2], parts=['x', ' x ']), dict(_ORDER[2], parts=['Paid']),
                     dict(_ORDER[2], parts=list(map(str, range(17)))), dict(_ORDER[2], tolerance=-1),
                     dict(_ORDER[3], format=[]), dict(_ORDER[3], format='YYYY'), dict(_TOTAL, label='Paid'),
                     dict(_TOTAL, total='Sub'), dict(type='subtotal', column='x', label='y')]:
            self.assertInvalid([rule])
        for rules in [None, {}, (), [required, dict(required, column=' Client ')],
                      [_TOTAL, dict(_TOTAL, tolerance=0.0)], [_regex('x'), _regex('x')],
                      [dict(required, column=str(i)) for i in range(33)]]:
            self.assertInvalid(rules)
