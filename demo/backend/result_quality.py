"""Read-only quality checks on one version of an extraction, with optional local edits."""
from collections import ChainMap
from contextlib import closing
import hashlib
from itertools import islice
import json
import math
import os
import re
import unicodedata

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from backend import (finance, quality_index, quality_rules, result_exports, result_pages,
                     result_revisions as revisions, revision_diffs, revision_history, revision_windows)
from backend.database import ParseTask, ResultRevision
from backend.storage_errors import storage_error


_INVALID = 'Invalid result quality request.'
_FAILED = 'Could not check result quality. Try again later.'
_CODES = quality_index.CODES
_KEYS = {'version', 'offset', 'limit', 'pending_only', 'code', 'changes', 'review_delta', 'rules_key', 'rules', 'audit',
         'compare_finance'}
_MAX_ISSUES = quality_index.MAX_ISSUES


def page_size():
    value = os.getenv('A23_QUALITY_PAGE_SIZE', '')
    if re.fullmatch('[1-9][0-9]?', value) and 5 <= int(value) <= 50:
        return int(value)
    return 10


async def read_request(request):
    try:
        return await revisions.read_request(request)
    except HTTPException as exc:
        if exc.status_code == 400 and exc.detail == revisions._INVALID:
            raise HTTPException(400, _INVALID) from None
        raise


def _parameters(task_id, payload):
    if not isinstance(payload, dict) or not payload.keys() <= _KEYS:
        raise HTTPException(400, _INVALID)
    offset, limit = payload.get('offset', 0), payload.get('limit', page_size())
    code = payload.get('code', '')
    if (type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= 100
            or type(payload.get('pending_only', False)) is not bool or not isinstance(code, str) or code not in _CODES):
        raise HTTPException(400, _INVALID)
    item = dict(task_id=task_id, version=payload.get('version'), changes=payload.get('changes', []),
                review_delta=payload.get('review_delta', {}), rules_key=payload.get('rules_key', ''))
    # A read-only check can have no edits at all. Use a no-op delta to share all
    # the writer's validation, including its cell, change count and payload limits.
    if item['review_delta'] == {}:
        item['review_delta'] = {'pending': []}
    try:
        revisions._validate({'items': [item]}, restore=False)
    except HTTPException as exc:
        if exc.detail == revisions._INVALID:
            raise HTTPException(400, _INVALID) from None
        raise
    if 'compare_finance' in payload:
        compare = payload['compare_finance']
        if (payload.keys() != {'version', 'compare_finance'} or not isinstance(compare, dict)
                or compare.keys() != {'version', 'rules'} or type(compare['version']) is not int
                or not 0 <= compare['version'] < 2**63):
            raise HTTPException(400, _INVALID)
    rules = quality_rules.compile_rules(payload.get('rules', []))
    if 'audit' in payload:
        audit = payload['audit']
        fields = {'row', 'rule', 'view', 'version', 'format', 'source'}
        if isinstance(audit, dict) and audit.get('view') == 'refunds':
            fields.update(('search', 'available_only', 'suggest'))
            search = audit.get('search', '')
            if (not isinstance(search, str) or len(search) > 128
                    or re.search(r'[\x00-\x1f\x7f\ud800-\udfff]', search)
                    or len(search.encode('utf-16-le')) > 256
                    or type(audit.get('available_only', True)) is not bool
                    or type(audit.get('suggest', False)) is not bool):
                raise HTTPException(400, _INVALID)
        if (not isinstance(audit, dict) or not audit.keys() <= fields
                or type(audit.get('row')) is not int or not 0 <= audit['row'] < 2**63
                or type(audit.get('rule')) is not int or not 0 <= audit['rule'] < 32
                or audit.get('source', 'current') not in ('snapshot', 'current')
                or (audit.get('source') == 'snapshot' and ('version' not in audit or rules.rules))
                or (audit.get('source') != 'snapshot' and audit['rule'] not in rules.installments)
                or ('version' in audit and (type(audit['version']) is not int or not 0 <= audit['version'] < 2**63
                                            or item['changes'] or payload.get('review_delta')))
                or ('format' in audit and audit['format'] not in ('json', 'csv'))
                or audit.get('view', 'entries') not in ('entries', 'allocations', 'refunds')
                or (audit.get('view') == 'refunds' and (
                    'version' in audit or 'format' in audit or 'payment_id' not in rules.installments[audit['rule']]))):
            raise HTTPException(400, _INVALID)
    return item, offset, limit, rules


# Keep these header and scalar rules in step with resultQuality in demo.html.
_IDENTITY = re.compile(
    r'姓名|名称|客户名称|商品名称|产品名称|公司名称|编号|订单号|发票号(?:码)?|合同号|证件号码|身份证号|'
    r'name|fullname|customername|productname|companyname|id|orderid|orderno|invoice(?:no|number|id)|contractno')
_TYPES = {
    'amount': finance.AMOUNT,
    'date': re.compile(
        r'日期|时间日期|生日|(?:出生|开票|签订|交易|支付|到期|入职|开始|结束|订单|发票|生产|申请|报销|交付|采购|收款)日期|'
        r'(?:birth|invoice|order|payment|transaction|due|start|end|delivery)?date|dateofbirth|dob'),
    'number': re.compile(
        r'数量|件数|人数|个数|总数|数值|数字|年龄|重量|单据数量|比例|(?:税率|taxrate|rate)%?|百分比|quantity|qty|count|number|age|weight|percentage|units|numericvalue'),
}
_ORIGIN = {'来源文件', '原文片段', '源文件', 'sourcefile', 'sourcefilename', 'sourceexcerpt'}
_NUMBER = re.compile(r'[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?', re.ASCII)


def _text(value):
    # Built-in checks additionally normalize compatibility forms such as full-width digits.
    return unicodedata.normalize('NFKC', quality_rules._text(value)).strip()


def _schema(columns):
    schema, required = {}, []
    for position, name in enumerate(columns):
        label = _text(name).lower()
        key = finance.field_key(label)
        if key in _ORIGIN:
            continue
        kind = next((kind for kind, pattern in _TYPES.items() if pattern.fullmatch(key)), '')
        if kind or _IDENTITY.fullmatch(key) or re.search(r'\*|必填|\brequired\b', label, re.ASCII):
            required.append((position, name))
        schema[name] = (position, kind)
    return schema, required


def _valid_number(value, money):
    parts = quality_rules.numeric_parts(value, money=money, percent=not money, display=True)
    if not parts:
        return False
    raw, _ = parts
    return bool(_NUMBER.fullmatch(raw)) and math.isfinite(float(raw.replace(',', '')))


def _inspect(data, schema, required, rules, signatures, row):
    """Never build a dense row for a sparse table. Column positions are stable within one task."""
    values, invalid = {}, []
    comparable = True
    for name, raw in data.items():
        if name not in schema:
            continue
        position, kind = schema[name]
        value = _text(raw)
        if isinstance(raw, (list, dict)):
            comparable = False
        if not value:
            continue
        values[position] = value
        if kind == 'date':
            if name not in rules.date_columns and not finance.calendar_day(value):
                invalid.append((position, name, kind))
        elif kind and not _valid_number(value, kind == 'amount'):
            if kind == 'amount' and name in rules.discounts and value.endswith('%') and _valid_number(value, False):
                continue
            invalid.append((position, name, kind))
    if not values and signatures is not None:
        return [{'code': 'empty', 'column': ''}]
    # One extra missing field is enough to flag truncation even for very wide schemas.
    missing = ((pos, name, 'missing') for pos, name in required if pos not in values)
    invalid.extend(islice(missing, _MAX_ISSUES + 1))
    issues = [{'code': code, 'column': name} for _, name, code in sorted(invalid)]
    if signatures is not None and comparable:
        encoded = json.dumps(sorted(values.items()), ensure_ascii=False, separators=(',', ':'))
        digest = hashlib.sha256(encoded.encode()).digest()
        first = signatures.setdefault(digest, row)
        if first != row:
            issues.append({'code': 'duplicate', 'column': '', 'matchRow': first})
    return issues


def _decisions(db, item, count):
    raw = db.scalar(select(ResultRevision.metadata_json).where(ResultRevision.task_id == item['task_id']))
    state = revisions._metadata(raw)
    changed = bool(state['rules_key'] or state['confirmed'] or state['pending']) and state['rules_key'] != item['rules_key']
    old = set()
    if changed:
        old = revisions._indices(state['confirmed'], count) | revisions._indices(state['pending'], count)
        state = dict(confirmed=[], pending=[], rules_key=item['rules_key'])
    _, confirmed, pending, explicit = revisions._review(item, state, count)
    if changed:
        pending.update(old | confirmed)
        confirmed.clear()
    return confirmed, pending, explicit, changed


def _historical_rows(db, task_id, rows):
    """Overlay sparse, independently verified history edits on the immutable baseline."""
    if isinstance(rows, revision_windows.Rows):
        with closing(result_pages.iter_rows(db, task_id, original=True)) as baseline:
            for i, row in enumerate(baseline):
                yield rows.values.get(i, row) or {}
    else:
        for row in rows:
            yield row or {}


def _public_reference(rule, value):
    # Resolve the exact ID first. Mask only at the display / export boundary,
    # never before matching where masked identifiers would collide.
    # The same ID can appear on either side of the link.
    if not all(revision_diffs._business_field(rule[key]) for key in ('payment_id', 'refund_ref')):
        return '[Redacted]'
    # Check components too: a path or token may follow a separator and
    # would otherwise be exposed by the original multi-reference cell.
    for part in finance.reference_parts(value):
        identifier, _ = finance.reference_assignment(part)
        if (revision_diffs._display(part) != part or
                (identifier != part and revision_diffs._display(identifier) != identifier)):
            return '[Redacted]'
    return revision_diffs._display(value)


def _historical_audit(db, item, audit, rules, offset, limit, report):
    """Read a retained intermediate snapshot. Original and head stream directly instead."""
    task_id, version = item['task_id'], audit['version']
    head = revision_history._task(db, task_id)
    if (head.version or 0) != item['version']:
        raise HTTPException(409, result_pages._STALE)
    if version > item['version']:
        raise HTTPException(409, revision_history._UNAVAILABLE)
    index = audit['row']
    try:
        if not revision_windows.candidate(db, item):
            raise revision_windows.Unsupported
        data, _ = revision_windows.historical_rows(db, task_id, version, {index})
    except revision_windows.Unsupported:
        # A legacy full replacement can have a different row count or schema.
        _, data, _ = revision_history.read_snapshot(db, task_id, version)
    rows, columns, _ = revisions._layout(data)
    if rows is None or index >= len(rows):
        raise HTTPException(400, _INVALID)
    with closing(_historical_rows(db, task_id, rows)) as records:
        details = quality_rules.installment_audit(audit, rules, columns, rows[index] or {}, records,
                                                  offset, limit, report=report, display_id=_public_reference)
    return dict(version=version, row_count=len(rows), audit=details)


def _check(db, item, offset, limit, rules, code, pending_only, builder=None, audit=None, report=None):
    task_id, version = item['task_id'], item['version']
    target = audit.get('version', version) if audit else version
    if target not in (0, version):
        return _historical_audit(db, item, audit, rules, offset, limit, report)
    original = target != version
    page = result_pages.read_page(db, task_id, version=version, original=original,
                                  offset=audit['row'] if audit else 0, limit=1 if audit else 0)
    count = page['result_page']['total']
    vertical = page['mode'] == 'fields'
    if audit and (vertical or audit['row'] >= count):
        raise HTTPException(400, _INVALID)
    # A legacy replacement's current review indices may exceed the original length.
    if original:
        confirmed, pending, explicit, changed = set(), set(), set(), False
    else:
        confirmed, pending, explicit, changed = _decisions(db, item, count)
    if vertical:
        # Cross-field rules need a single ordered map. This projection excludes
        # evidence, trace HTML and source documents even for very large inputs.
        fields = result_pages.read_page(db, task_id, version=version, limit=count)['fields']
        if len(fields) != count:
            raise HTTPException(409, result_pages._INCOMPLETE)
        names = list(fields)
    else:
        names = page['columns']
    columns = frozenset(names)
    changes = {}
    for change in item['changes']:
        i, field = change['row'], change['field']
        if i >= count or field not in columns or (vertical and names[i] != field):
            raise HTTPException(400, revisions._COORDINATE)
        changes.setdefault(i, {})[field] = change['value']

    def overlay(i, data):
        values = {name: value.get('value') if isinstance(value, dict) else value for name, value in data.items()}
        for name, value in changes.get(i, {}).items():
            previous = values.get(name)
            if isinstance(previous, (dict, list)):
                raise HTTPException(400, revisions._COORDINATE)
            if name not in values or type(previous) is not type(value) or previous != value:
                values[name] = value
                if i not in explicit:
                    confirmed.discard(i)
                    pending.add(i)
        return values

    if vertical:
        values = {}
        for i, (key, value) in enumerate(fields.items()):
            values.update(overlay(i, {key: value}))
        business = rules.fields(values)
        records = ({key: val} for key, val in values.items())
    else:
        def projected(*, payment_pass=False):
            with closing(result_pages.iter_rows(db, task_id, original)) as source:
                for i, data in enumerate(source):
                    if payment_pass:
                        # A draft refund/date on a later page can reopen an
                        # earlier installment. Project just the edited cells
                        # over the raw row. The payment reader understands
                        # wrapped values and never changes review decisions.
                        yield ChainMap(changes[i], data) if i in changes else data
                    else:
                        yield overlay(i, data)

        if audit:
            # Reconcile the requested contract even if the row has no findings.
            # The anchor and stream must use the same draft overlay and version.
            anchor = overlay(audit['row'], page['rows'][0])
            with closing(projected()) as records:
                details = quality_rules.installment_audit(audit, rules, columns, anchor, records, offset, limit,
                                                          report=report, display_id=_public_reference)
            if audit.get('view') == 'refunds':
                # An edit may target a cell outside the visible result page.
                # Allow reverting a draft without returning the original value.
                field = rules.installments[audit['rule']]['refund_ref']
                original_cell = page['rows'][0].get(field)
                if isinstance(original_cell, dict):
                    original_cell = original_cell.get('value')
                details['unchanged'] = original_cell == anchor.get(field)
            result = dict(version=target, audit=details)
            if 'version' in audit:
                result['row_count'] = count
            return result

        schema, required = _schema(names)
        # The final payment may be on any page. Use the same read snapshot and
        # edit overlay for both passes without retaining the full table.
        if rules.installments:
            with closing(projected(payment_pass=True)) as payments:
                optional = rules.prepare_installments(payments, columns)
            # A schedule may leave actuals blank. Explicit required markers still apply.
            required = [(pos, name) for pos, name in required if name not in optional or
                        re.search(r'\*|必填|\brequired\b', _text(name).lower(), re.ASCII)]
        records = projected()
    signatures = None if vertical else {}
    rows = []
    total = awaiting = approved = 0
    # Exceptions may retain the stack past session teardown. Close the cursor
    # here even when a rule's complexity budget aborts a partially read page.
    with closing(records):
        for i, data in enumerate(records):
            if vertical:
                schema, required = _schema(data)
            issues = _inspect(data, schema, required, rules, signatures, i)
            issues.extend(business.get(names[i], []) if vertical else rules.row(data, columns))
            if not issues:
                if i not in confirmed and i not in pending:
                    continue
                issues = [{'code': 'manual', 'column': ''}]
            done = i in confirmed
            approved += done
            awaiting += not done
            if builder is not None:
                builder.add(i, done, issues)
            if pending_only and done:
                continue
            if code and not any(issue['code'] == code for issue in issues):
                continue
            total += 1
            if not offset < total <= offset + limit:
                continue
            rows.append(quality_index.record(i, done, issues, code))
    return dict(version=version, offset=offset, limit=limit, total=total, pending=awaiting,
                confirmed=approved, rules_changed=changed, rows=rows)


def _cache_key(connection, item, rules):
    stamp = quality_index.snapshot_stamp(connection)
    if stamp is None:
        return None
    # The browser's persistent rules_key alone cannot identify the rules.
    # Use canonical definitions so omitted defaults and equivalent currency
    # aliases share an index. The regex source is sufficient without its matcher.
    definitions = [{k: v for k, v in rule.items() if k != 'matcher'} for rule in rules.rules]
    # Day rollover can end a grace period. Invalidate computed findings without
    # changing the persistent rules_key or the human decisions stored with it.
    day = rules.today.isoformat() if rules.today else None
    data = json.dumps([item, definitions, rules.work_left, day], default=str, sort_keys=True, separators=(',', ':'))
    return 'quality', stamp, hashlib.sha256(data.encode()).digest()


def _snapshot(db, task_id, version):
    snapshot = revision_history.finance_snapshot(db, task_id, version)
    if snapshot is None:
        raise HTTPException(409, 'This version has no financial rule snapshot. Select current rules to recalculate.')
    return snapshot


def _compare_finance(db, item, compare):
    """Compare two sets of rules without scanning any ledger or loading historical result blobs."""
    day = quality_rules.date.today().isoformat()
    active = quality_rules.freeze_finance(compare['rules'], day)
    task_id = item['task_id']
    version = compare['version']
    head = revision_history._task(db, task_id).version or 0
    if head != item['version']:
        raise HTTPException(409, result_pages._STALE)
    if version not in (0, head) and version not in db.scalars(revision_history.retained_versions(task_id)).all():
        raise HTTPException(409, revision_history._UNAVAILABLE)
    saved = _snapshot(db, task_id, version)
    return dict(version=version, engine_version=finance.ENGINE_VERSION, snapshot_engine_version=saved.get('engine_version'),
                snapshot_sha256=finance.rule_sha256(saved), snapshot_review_date=saved['review_date'], review_date=day,
                changes=finance.rule_changes(saved, active['rules'] if active else [], day))


def check(db, task_id, payload):
    params = _parameters(task_id, payload)
    output = payload.get('audit', {}).get('format')
    if not output:
        result = _read(db, task_id, payload, *params)
        rules = params[-1]
        if 'audit' not in payload and rules.installments:
            result['review_date'] = (rules.today or quality_rules.date.today()).isoformat()
        return result
    try:
        with result_exports.installment_report(output) as report:
            result = _read(db, task_id, payload, *params, report=report)
            # The database snapshot has already been released. Never send
            # bytes until the entire ledger and both detail views succeeded.
            report.finish(output, result['version'], bool(payload.get('changes')), result['audit'])
            return report.response
    except OSError as exc:
        raise (storage_error(exc) or HTTPException(503, _FAILED)) from None


def _read(db, task_id, payload, item, offset, limit, rules, *, report=None):
    owned = False
    try:
        connection, owned = quality_index.read_snapshot(db)
        if 'compare_finance' in payload:
            result = _compare_finance(db, item, payload['compare_finance'])
            _verify_head(db, connection, task_id, item['version'])
            return result
        code, pending_only = payload.get('code', ''), payload.get('pending_only', False)
        builder = None
        # The findings index stores no transaction details or monetary values.
        # Never index caller-owned transactions, which may later roll back.
        audit = payload.get('audit')
        if audit and audit.get('source') == 'snapshot':
            # Pin the effective rules and data to the same SQLite read transaction.
            snapshot = _snapshot(db, task_id, audit['version'])
            rules = quality_rules.replay_finance(snapshot)
            if audit['rule'] not in rules.installments:
                raise HTTPException(400, _INVALID)
        budget = quality_index.capacity_bytes() if owned and not audit else 0
        if budget:
            key = _cache_key(connection, item, rules)
            if key is not None:
                cached = quality_index.cache_get(key)
                if cached is not None:
                    head = db.execute(select(ParseTask.status, ResultRevision.version)
                                      .outerjoin(ResultRevision, ResultRevision.task_id == ParseTask.task_id)
                                      .where(ParseTask.task_id == task_id)).first()
                    if head and head.status in ('parsed', 'completed') and (head.version or 0) == item['version']:
                        return quality_index.page(cached, item['version'], offset, limit, rules, code, pending_only)
                builder = quality_index.Builder(rules, budget)
        result = _check(db, item, offset, limit, rules, code, pending_only, builder, audit, report)
        if audit:
            result['audit']['engine_version'] = finance.ENGINE_VERSION
            if 'source' in audit:
                definition = quality_rules.effective_rule(rules.installments[audit['rule']], result['audit']['as_of'])
                result['audit'].update(source=audit['source'], sha256=finance.rule_sha256(definition))
            if audit.get('source') == 'snapshot':
                result['audit'].update(snapshot_sha256=finance.rule_sha256(snapshot),
                                       snapshot_engine_version=snapshot.get('engine_version'),
                                       snapshot_review_date=snapshot['review_date'])
        if builder is not None:
            builder.store(key, result['rules_changed'])
        _verify_head(db, connection, task_id, item['version'])
        return result
    except (SQLAlchemyError, OSError) as exc:
        raise (storage_error(exc) or HTTPException(503, _FAILED)) from exc
    except (ValueError, TypeError, RecursionError, ArithmeticError):
        raise HTTPException(409, result_pages._INCOMPLETE) from None
    finally:
        if owned:
            db.rollback()


def _verify_head(db, connection, task_id, version):
    if connection.dialect.name != 'sqlite':
        # On READ COMMITTED backends a writer may commit between projections.
        latest = db.scalar(select(ResultRevision.version).where(ResultRevision.task_id == task_id))
        if (latest or 0) != version:
            raise HTTPException(409, result_pages._STALE)
