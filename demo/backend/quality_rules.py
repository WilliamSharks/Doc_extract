"""Request-scoped business checks matching demo.html's businessRules."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Callable, NoReturn

from fastapi import HTTPException

from backend import finance


_EXTRA = {
    'required': set(), 'range': {'min', 'max'}, 'date': {'format'}, 'regex': {'pattern'},
    'sum': {'parts', 'tolerance'}, 'subtotal': {'label', 'subtotal', 'total', 'tolerance'},
    **{kind: {*keys, 'tolerance'} for kind, keys in finance.OPERANDS.items()},
}
for _kind in ('tax', 'discount'):
    _EXTRA[_kind].update(('rounding', 'precision'))
_EXTRA['installments'].update(finance.SCHEDULE_FIELDS,
                              ['as_of', 'grace_days', 'grace_mode', 'holidays', 'workdays', 'allocation', 'precision'])
_INSTALLMENT_LIMIT = 'Too many installment groups or invalid entries. Split the file or use fewer rules.'
_MAX_INSTALLMENT_GROUPS = 100_000
_MAX_FIFO_PLANS = 100_000
_FORMATS = ('YYYY-MM-DD', 'YYYY/MM/DD', 'YYYY.MM.DD', 'YYYYMMDD', 'YYYY年MM月DD日',
            'DD/MM/YYYY', 'MM/DD/YYYY')
_SPACE = finance.TEXT_SPACE
_REPEAT = re.compile(r'\{([0-9]{1,4})(?:,([0-9]{1,4}))?\}')
_MAX_PATTERN_WORK = 20_000_000
_Test = Callable[[str], bool]


def _invalid() -> NoReturn:
    raise HTTPException(400, 'Invalid business rules. Check the rule set and try again.')


def _short(value) -> bool:
    # The browser's 128-character rule limit counts UTF-16 code units.
    return (isinstance(value, str) and 0 < len(value) <= 128
            and not re.search(r'[\x00-\x1f\ud800-\udfff]', value)
            and len(value.encode('utf-16-le')) <= 256)


def _name(value) -> str:
    if not _short(value) or '\x7f' in value:
        _invalid()
    name = value.strip(_SPACE)
    if name in ('', '__proto__', 'constructor', 'prototype'):
        _invalid()
    return name


def _accepts(part: str | _Test) -> _Test:
    return part.__eq__ if isinstance(part, str) else part


class _Pattern:
    """Parse only literals, single-character classes and bounded repetitions."""

    def __init__(self, pattern: str):
        self.pattern = pattern
        self.pos = int(pattern.startswith('^'))
        self.tokens = []
        self.minimum = self.maximum = 0
        while self.pos < len(pattern):
            ch = pattern[self.pos]
            if ch == '$' and self.pos == len(pattern) - 1:
                break
            if ch in '^$*+?{}()]|':
                _invalid()
            if ch == '[':
                test = self._character_class()
            elif ch == '.':
                self.pos += 1
                test = lambda c: c not in '\n\r\u2028\u2029'
            else:
                test = _accepts(self._atom())
            lo = hi = 1
            suffix = pattern[self.pos:self.pos + 1]
            if suffix in ('*', '+', '?'):
                lo, hi = int(suffix == '+'), 1 if suffix == '?' else 1024
                self.pos += 1
            elif suffix == '{':
                match = _REPEAT.match(pattern, self.pos)
                if not match:
                    _invalid()
                lo, hi = int(match[1]), int(match[2] or match[1])
                if not hi or not lo <= hi <= 1024:
                    _invalid()
                self.pos = match.end()
            self.minimum += lo
            self.maximum += hi
            self.tokens.append((test, lo, hi))
        if not self.tokens or self.minimum > 1024:
            _invalid()

    def _take(self) -> str:
        if self.pos >= len(self.pattern):
            _invalid()
        self.pos += 1
        return self.pattern[self.pos - 1]

    def _atom(self) -> str | _Test:
        ch = self._take()
        if ch != '\\':
            return ch
        esc = self._take()
        if esc in '^$.*+?{}()[]|\\/-':
            return esc
        if esc in 'dDsSwW':
            positive = {
                'd': lambda c: '0' <= c <= '9',
                's': _SPACE.__contains__,
                'w': lambda c: c == '_' or (c.isascii() and c.isalnum()),
            }[esc.lower()]
            return positive if esc.islower() else lambda c: not positive(c)
        if esc == 'u':
            digits = self.pattern[self.pos:self.pos + 4]
            if re.fullmatch(r'[a-fA-F0-9]{4}', digits):
                self.pos += 4
                return chr(int(digits, 16))
        _invalid()

    def _character_class(self) -> _Test:
        self.pos += 1
        inverted = self.pattern.startswith('^', self.pos)
        self.pos += int(inverted)
        tests = []
        while not self.pattern.startswith(']', self.pos):
            if self.pattern.startswith('[', self.pos):
                _invalid()
            a = self._atom()
            if self.pattern.startswith('-', self.pos) and not self.pattern.startswith('-]', self.pos):
                self.pos += 1
                b = self._atom()
                if not isinstance(a, str) or not isinstance(b, str) or a > b:
                    _invalid()
                tests.append(lambda c, start=a, end=b: start <= c <= end)
            else:
                tests.append(_accepts(a))
        if not tests:
            _invalid()
        self.pos += 1
        return lambda c: any(test(c) for test in tests) != inverted

    def matches(self, value: str, budget: RuleSet) -> bool:
        size = len(value)
        if not self.minimum <= size <= min(1024, self.maximum):
            return False
        # Charge even for failed matches. Pattern length bounds token count and
        # the combined number of alternatives inside all character classes.
        budget.work_left -= len(self.pattern) * (size + 1)
        if budget.work_left < 0:
            raise HTTPException(413, 'The rule check is too complex. Use fewer or simpler patterns.')
        if self.minimum == self.maximum:
            pos = 0
            for test, count, _ in self.tokens:
                for _ in range(count):
                    if not test(value[pos]):
                        return False
                    pos += 1
            return True

        # Each previous offset contributes once while it is reachable through
        # the current token's repetition window. No recursion or backtracking.
        previous = bytearray(size + 1)
        previous[0] = 1
        for test, lo, hi in self.tokens:
            current = bytearray(size + 1)
            start = reachable = 0
            for end in range(size + 1):
                if end and not test(value[end - 1]):
                    start, reachable = end, 0
                if end - lo >= start:
                    reachable += previous[end - lo]
                if end - hi - 1 >= start:
                    reachable -= previous[end - hi - 1]
                current[end] = reachable > 0
            previous = current
        return bool(previous[size])


def _limit(value) -> Decimal:
    if type(value) not in (int, float) or (type(value) is int and value.bit_length() > 1024):
        _invalid()
    try:
        if not math.isfinite(value):
            _invalid()
    except OverflowError:
        _invalid()
    return Decimal(str(value))


def _integer(value, maximum):
    # JSON 1 and 1.0 are the same number in the browser. Never coerce bool or text.
    if type(value) not in (int, float) or not 0 <= value <= maximum or int(value) != value:
        _invalid()
    return int(value)


def _precision(mapping):
    if not isinstance(mapping, dict) or len(mapping) > 32:
        _invalid()
    normalized = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not re.fullmatch('[a-zA-Z]{3}', key):
            _invalid()
        code = finance.currency_code(key)
        if code in normalized:
            _invalid()
        normalized[code] = _integer(value, 4)
    return dict(sorted(normalized.items()))


def _installment_options(item, rule, fields):
    for key in finance.SCHEDULE_FIELDS:
        if key in item:
            rule[key] = _name(item[key])
            fields.append(rule[key])
    if 'as_of' in item:
        value = item['as_of']
        if not isinstance(value, str) or not _valid_date(value, 'YYYY-MM-DD'):
            _invalid()
        rule['as_of'] = value
    if grace := _integer(item.get('grace_days', 0), 365):
        rule['grace_days'] = grace
    mode = item.get('grace_mode', 'calendar')
    if mode not in ('calendar', 'business'):
        _invalid()
    if mode == 'business':
        rule['grace_mode'] = mode
    for key in ('holidays', 'workdays'):
        dates = item.get(key, [])
        if (not isinstance(dates, list) or len(dates) > 366 or (dates and mode != 'business')
                or any(not isinstance(day, str) or not _valid_date(day, 'YYYY-MM-DD') for day in dates)
                or len(set(dates)) != len(dates)):
            _invalid()
        if dates:
            rule[key] = sorted(dates)
    if not set(rule.get('holidays', ())).isdisjoint(rule.get('workdays', ())):
        _invalid()
    allocation = item.get('allocation', 'direct')
    if allocation not in ('direct', 'fifo'):
        _invalid()
    if allocation == 'fifo':
        # Never choose an amount or a due date by guesswork when reallocating.
        if 'planned' not in rule or 'due' not in rule:
            _invalid()
        rule['allocation'] = allocation
        if ('payment_id' in rule) != ('refund_ref' in rule):
            _invalid()
    elif {'payment_date', 'refund', 'payment_id', 'refund_ref'} & rule.keys():
        _invalid()
    if 'precision' in item and 'payment_id' not in rule:
        _invalid()


def _validate(item):
    kind = item.get('type') if isinstance(item, dict) else None
    if not isinstance(kind, str) or kind not in _EXTRA or item.keys() - {'type', 'column'} - _EXTRA[kind]:
        _invalid()
    column = _name(item.get('column'))
    rule = dict(type=kind, column=column)
    if kind == 'range':
        for key in ('min', 'max'):
            if key in item:
                rule[key] = _limit(item[key])
        if len(rule) == 2 or ('min' in rule and 'max' in rule and rule['min'] > rule['max']):
            _invalid()
    elif kind == 'date':
        if item.get('format') not in _FORMATS:
            _invalid()
        rule['format'] = item['format']
    elif kind == 'regex':
        if not _short(item.get('pattern')):
            _invalid()
        rule['pattern'] = item['pattern']
    elif kind in ('sum', 'subtotal') or kind in finance.OPERANDS:
        rule['tolerance'] = _limit(item.get('tolerance', 0))
        if rule['tolerance'] < 0:
            _invalid()
        if kind in finance.OPERANDS:
            for key in finance.OPERANDS[kind]:
                rule[key] = _name(item.get(key))
            fields = [column, *(rule[key] for key in finance.OPERANDS[kind])]
            if 'rounding' in item:
                mode = item['rounding']
                if not isinstance(mode, str) or mode not in finance.ROUNDING:
                    _invalid()
                if mode != 'HALF_UP':
                    rule['rounding'] = mode
            if 'precision' in item and (precision := _precision(item['precision'])):
                rule['precision'] = precision
            if kind == 'installments':
                _installment_options(item, rule, fields)
            if len(set(fields)) != len(fields):
                _invalid()
        elif kind == 'sum':
            parts = item.get('parts')
            if not isinstance(parts, list) or not 1 <= len(parts) <= 16:
                _invalid()
            rule['parts'] = [_name(part) for part in parts]
            if len({column, *rule['parts']}) != len(parts) + 1:
                _invalid()
        else:
            rule['label'] = _name(item.get('label'))
            for key in ('subtotal', 'total'):
                if key in item:
                    rule[key] = _name(item[key])
            if rule['label'] == column or rule.get('subtotal') == rule.get('total'):
                _invalid()
    return rule


def _text(value) -> str:
    if isinstance(value, dict):
        value = value.get('value')
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        # Match JavaScript's ordinary decimal notation even for e.g. 1e-6.
        if value == 0:
            return '0'
        if 1e-6 <= abs(value) < 1e21:
            return format(Decimal(str(value)), 'f').removesuffix('.0')
        return str(value).replace('e-0', 'e-')
    return str(value).strip(_SPACE)


def _valid_date(value, fmt):
    if len(value) != len(fmt):
        return False
    parts = []
    for token in ('YYYY', 'MM', 'DD'):
        index = fmt.index(token)
        part = value[index:index + len(token)]
        if not part.isascii() or not part.isdigit():
            return False
        parts.append(int(part))
        fmt = fmt.replace(token, part)
    try:
        date(*parts)
        return value == fmt
    except ValueError:
        return False


_NUMBER = re.compile(r'([+-]?)([0-9]{1,3}(?:,[0-9]{3})+|[0-9]*)(?:\.([0-9]+))?(?:[eE]([+-]?[0-9]{1,3}))?')
_PREFIX = re.compile(rf'^([+-]?)\s*({finance.PREFIX})\s*', re.I)
_SUFFIX = re.compile(rf'(万元|{finance.SUFFIX})$', re.I)


def numeric_parts(raw, *, money=True, percent=True, display=False):
    """Strip one display unit and one sign. Keep in sync with numericParts in demo.html."""
    raw = raw.replace('−', '-')
    negative = raw.startswith('(') and raw.endswith(')')
    if negative:
        raw = raw[1:-1].strip(_SPACE)
    rate = percent and raw.endswith('%')
    if rate:
        raw = raw[:-1].rstrip(_SPACE)
    elif money:
        prefix = _PREFIX.match(raw)
        if prefix:
            raw = prefix[1] + raw[prefix.end():]
        suffix = _SUFFIX.search(raw)
        if suffix:
            if suffix[1] == '万元' and not display:
                return None  # No implicit conversion of amounts in ten-thousands.
            if prefix and not (prefix[2].upper() in ('¥', 'CNY', 'RMB', '人民币') and suffix[1] in ('元', '万元')):
                return None
            raw = raw[:suffix.start()].rstrip(_SPACE)
        if not negative and raw.startswith('(') and raw.endswith(')'):
            negative = True
            raw = raw[1:-1].strip(_SPACE)
    if negative:
        if raw.startswith(('-', '+')):
            return None
        raw = '-' + raw
    return raw, rate


def _number(raw: str, row_unit='') -> finance.Number | None:
    if not raw or len(raw) > 128:
        return None
    original = unicodedata.normalize('NFKC', raw)
    parts = numeric_parts(original)
    if not parts:
        return None
    raw, rate = parts
    match = _NUMBER.fullmatch(raw)
    if not match or not (match[2] or match[3]) or abs(int(match[4] or 0)) > 324:
        return None
    amount = Decimal(raw.replace(',', ''))
    if rate:
        sign, digits, exponent = amount.as_tuple()
        amount = Decimal((sign, digits, exponent - 2))
    return finance.Number(amount, rate, finance.amount_currency(original, row_unit=row_unit))


def _amount(raw: str) -> Decimal | None:
    number = _number(raw)
    return number.value if number else None


def _identifier(value, *, reference=False):
    # Distinguish a blank optional cell from an invalid or oversized ID.
    text = _text(value)
    if not text:
        return text
    maximum = 2048 if reference else 128
    if (len(text) > maximum or re.search(r'[\x00-\x1f\x7f\ud800-\udfff]', text)
            or len(text.encode('utf-16-le')) > 2 * maximum):
        return None
    return text


def _payment_entry(data, rule, fields, day, cutoff, unit, raw, declared, *, evidence=None):
    if fields is None:
        return None, '', None, 'schedule'
    amounts = []
    for name, text in ((rule['payment'], raw), (rule['column'], declared),
                       (fields.get('planned'), _text(data.get(fields.get('planned')))),
                       (fields.get('refund'), _text(data.get(fields.get('refund'))))):
        if text:
            parsed = _number(text, unit)
            if not parsed or parsed.percent:
                return None, '', None, 'payment'
            amounts.append((name, parsed))
    if not fields and not raw:
        return None, '', None, 'payment'
    currency = finance.common_unit(unit, amounts)
    if not currency:
        return None, '', None, 'currency'
    values = {name: number.value for name, number in amounts}
    actual, target = values.get(rule['payment']), values.get(fields.get('planned'))
    status, due = _text(data.get(fields.get('status'))), _text(data.get(fields.get('due')))
    payment_date = refund = None
    if rule.get('allocation') == 'fifo':
        payment_date = _text(data.get(fields['payment_date'])) if 'payment_date' in fields else None
        refund = values.get(fields['refund'], Decimal(0)) if 'refund' in fields else None
        identifiers = None
        if 'payment_id' in fields:
            identifiers = (_identifier(data.get(fields['payment_id'])),
                           _identifier(data.get(fields['refund_ref']), reference=True))
        entry, reason = finance.fifo_payment(actual, target, status, due, day, payment_date=payment_date,
                                             refund=refund, identifiers=identifiers)
    else:
        entry = finance.classify_payment(actual, target, status, due, day, rule['tolerance'], cutoff=cutoff)
        reason = 'schedule' if entry is None else None
    if evidence is not None:
        evidence.update(actual=actual, target=target, status=status, due=due, posted=payment_date, refund=refund)
    return entry, currency, values.get(rule['column']), reason


def installment_audit(request, rules, columns, anchor, records, offset, limit, *, report=None, display_id=None):
    """Read one requested ledger with exactly the same binding and parsing as the quality pass."""
    rule = rules.installments[request['rule']]
    day = date.fromisoformat(rule['as_of']) if 'as_of' in rule else rules.today
    cutoff = finance.warning_cutoff(day, rule)
    audit = finance.InstallmentAudit(request, rule, day, cutoff, offset, limit, report=report, display_id=display_id)
    contract = _text(anchor.get(rule['contract']))
    if not contract or len(contract) > 128 or len(contract.encode('utf-16-le')) > 256:
        return audit.invalid('payment')
    fields = finance.schedule_fields(rule, columns)
    names = finance.currency_columns(columns)

    def parse(data, unit, evidence=None):
        return _payment_entry(data, rule, fields, day, cutoff, unit,
                              _text(data.get(rule['payment'])), _text(data.get(rule['column'])), evidence=evidence)

    with localcontext() as context:
        context.prec = 2048
        _, currency, _, error = parse(anchor, finance.row_currency(anchor, names))
        if error:
            return audit.invalid(error, currency or None)
        for row, data in enumerate(records):
            if _text(data.get(rule['contract'])) != contract:
                continue
            details = {}
            unit = finance.row_currency(data, names)
            entry, ccy, total, reason = parse(data, unit, details)
            if reason:
                # Ignore unrelated currencies, but do not infer a payment from an invalid same-ledger row.
                if (ccy or unit) == currency:
                    return audit.invalid(reason, currency)
                continue
            if ccy != currency:
                continue
            if audit.count >= _MAX_INSTALLMENT_GROUPS:
                raise HTTPException(413, _INSTALLMENT_LIMIT)
            if entry and entry.plan and len(audit.group.plans) >= _MAX_FIFO_PLANS:
                raise HTTPException(413, 'Too many planned installments for payment allocation. '
                                         'Split the file or use fewer rules.')
            audit.add(row, entry, total, **details)
        return audit.result(currency, bool(fields))


@dataclass
class _Bucket:
    amount: Decimal = Decimal(0)
    seen: bool = False
    invalid: bool = False
    currency: str = ''

    def add(self, amount, currency):
        if amount is None:
            self.invalid = True
        else:
            self.currency = finance.combine(self.currency, currency)
            self.amount += amount
            self.seen = True


class _Totals:
    def __init__(self):
        self.subtotal, self.total = _Bucket(), _Bucket()

    def update(self, rule, label, raw, currency):
        if label == rule.get('total'):
            bucket = self.total
            self.total = _Bucket()
        elif label == rule.get('subtotal'):
            bucket = self.subtotal
        else:
            if raw:
                value = _amount(raw)
                self.subtotal.add(value, currency)
                self.total.add(value, currency)
            return None
        self.subtotal = _Bucket()
        return bucket


def _messages(rule):
    """Static per-rule messages, also used to resolve numeric issue IDs on a cache hit."""
    kind = rule['type']
    if kind in finance.OPERANDS:
        for reason in finance.REASONS[kind]:
            yield finance.MESSAGES[reason]
    elif kind == 'subtotal':
        yield '汇总无法核对，请检查汇总数值与明细。', 'Cannot verify the summary. Check the summary and detail values.'
        yield '汇总与明细之和不符，超出允许误差。', 'The summary differs from the detail sum beyond the allowed tolerance.'
    elif kind == 'required':
        yield '此字段必填。', 'A value is required.'
        yield '文档缺少此必填字段。', 'Required field is missing from this document.'
    elif kind == 'sum':
        yield '请检查合计及各项数值。', 'Check the total and each component.'
        yield '合计与各项之和不符，超出允许误差。', 'The total differs from the component sum beyond the allowed tolerance.'
    elif kind == 'range':
        bounds = f"{rule.get('min', '−∞')} … {rule.get('max', '+∞')}"
        yield f'请输入范围内的数值（{bounds}）。', f'Enter a number in range ({bounds}).'
    elif kind == 'date':
        fmt = rule['format']
        yield f'请使用有效日期格式 {fmt}', f'Use a valid date in {fmt} format.'
    elif kind == 'regex':
        yield '格式与指定的正则规则不符。', 'The value does not match the specified pattern.'
    if kind in ('sum', 'subtotal'):
        yield '币种不一致，无法直接合计。请按币种分别核对。', 'Currencies differ. Check the totals for each currency separately.'


class RuleSet:
    """One instance per document. Feed horizontal rows once, in document order."""

    def __init__(self, rules):
        self.rules = rules
        self.catalog = [[dict(column=r['column'], code='business', zh=zh, en=en)
                         for zh, en in _messages(r)] for r in rules]
        self.date_columns = {r['column'] for r in rules if r['type'] == 'date'}
        self.discounts = {r['discount'] for r in rules if r['type'] == 'discount'}
        self._totals = {i: _Totals() for i, rule in enumerate(rules) if rule['type'] == 'subtotal'}
        self._money = {i for i, rule in enumerate(rules)
                       if rule['type'] in ('sum', 'subtotal') and finance.money_rule(rule)}
        self._financial = any(rule['type'] in finance.OPERANDS and rule['type'] != 'installments' for rule in rules)
        self.installments = {i: rule for i, rule in enumerate(rules) if rule['type'] == 'installments'}
        self._installment_issues = {}
        self.today = date.today() if any('as_of' not in rule for rule in self.installments.values()) else None
        self._row = 0
        self._currency_names = None
        self._first = True
        self.work_left = _MAX_PATTERN_WORK

    def prepare_installments(self, records, columns):
        """Aggregate interleaved contracts before returning pages in source order."""
        active = {i: rule for i, rule in self.installments.items()
                  if rule['column'] in columns or {rule['contract'], rule['payment']} <= columns}
        if not active:
            return set()
        bindings = {i: finance.schedule_fields(rule, columns) for i, rule in active.items()}
        dates = {i: date.fromisoformat(rule['as_of']) if 'as_of' in rule else self.today for i, rule in active.items()}
        cutoffs = {i: finance.warning_cutoff(dates[i], rule) for i, rule in active.items()}
        optional = {rule['column'] for rule in active.values()}
        for i, fields in bindings.items():
            if fields:
                optional.update(fields.values())
                optional.add(active[i]['payment'])
        names = finance.currency_columns(columns)
        groups, incomplete, targeted = {}, set(), {}
        plan_count = posting_count = 0
        # Store a small integer per finding instead of the names, text or amounts.
        issues = self._installment_issues
        with localcontext() as context:
            context.prec = 2048
            for row, data in enumerate(records):
                unit = finance.row_currency(data, names)
                for index, rule in active.items():
                    column, payment = rule['column'], rule['payment']
                    contract = _text(data.get(rule['contract']))
                    raw, declared = _text(data.get(payment)), _text(data.get(column))
                    fields = bindings[index]
                    if not (contract or raw or declared):
                        keys = ('planned', 'refund', 'payment_id', 'refund_ref')
                        if not fields or not any(_text(data.get(fields[k])) for k in keys if k in fields):
                            continue
                    valid_id = contract and len(contract) <= 128 and len(contract.encode('utf-16-le')) <= 256
                    entry, currency, total, reason = _payment_entry(
                        data, rule, fields, dates[index], cutoffs[index], unit, raw, declared) if valid_id else (
                            None, '', None, 'payment')
                    if entry is not None:
                        key = index, contract, currency
                        if key not in groups:
                            plans = [] if rule.get('allocation') == 'fifo' else None
                            groups[key] = finance.Installments(plans=plans)
                        if entry.plan:
                            plan_count += 1
                            if plan_count > _MAX_FIFO_PLANS:
                                raise HTTPException(413, 'Too many planned installments for payment allocation. '
                                                         'Split the file or use fewer rules.')
                        if entry.posting:
                            posting_count += 1
                            if posting_count > _MAX_INSTALLMENT_GROUPS:
                                raise HTTPException(413, _INSTALLMENT_LIMIT)
                            if key not in targeted:
                                targeted[key] = finance.TargetedLedger()
                            targeted[key].add(row, entry.posting)
                        groups[key].add(row, entry, total)
                        if entry.overdue:
                            reason = 'grace' if rule.get('grace_days') and _text(data.get(fields.get('due'))) else 'overdue'
                    if reason:
                        issues[row, index] = finance.REASONS['installments'].index(reason)
                    # Never report a shortfall from a knowingly incomplete ledger.
                    # The invalid payment itself already carries the actionable issue.
                    if entry is None and reason and valid_id:
                        # FIFO can infer a shared currency from individually
                        # labelled amounts even without a currency column.
                        scope = (currency or unit) if rule.get('allocation') == 'fifo' else unit
                        if scope:
                            incomplete.add((index, contract, scope))
                    if len(groups) + len(issues) > _MAX_INSTALLMENT_GROUPS:
                        raise HTTPException(413, _INSTALLMENT_LIMIT)
            # Resolve after the stream ends. A later page may contain an earlier
            # receipt or expose a duplicate, invalidating a previously unique ID.
            for key, ledger in targeted.items():
                places = finance.currency_places(active[key[0]], key[2])
                for row, reason in ledger.reconcile(places=places).items():
                    issues[row, key[0]] = finance.REASONS['installments'].index(reason)
                if ledger.errors:
                    incomplete.add(key)
            if len(groups) + len(issues) > _MAX_INSTALLMENT_GROUPS:
                raise HTTPException(413, _INSTALLMENT_LIMIT)
            targeted.clear()
            for key, group in groups.items():
                if key in incomplete:
                    continue
                index = key[0]
                rule = active[index]
                if group.plans:
                    overdue = 'grace' if rule.get('grace_days') else 'overdue'
                    for row, reason in group.allocate(cutoffs[index], rule['tolerance'], overdue):
                        issues[row, index] = finance.REASONS['installments'].index(reason)
                reason = group.issue(rule['tolerance'], bool(bindings[index]))
                if reason:
                    issues.setdefault((group.last, index), finance.REASONS['installments'].index(reason))
        return optional

    def row(self, data, columns=None, *, line_evidence=None):
        found = self._check(data, columns, self._first, vertical=False, line_evidence=line_evidence)
        self._first = False
        self._row += 1
        return found

    def fields(self, data):
        if not data:
            return {}
        first = next(iter(data))
        results = {}
        for issue in self._check(data, data.keys(), True, vertical=True):
            key = issue['column'] if issue['column'] in data else first
            results.setdefault(key, []).append(issue)
        return results

    def _check(self, data, columns, first, *, vertical, line_evidence=None):
        if not self.rules:
            return []
        # Account for 128-digit amounts, NFKC expansion and exponents ±324
        # without changing the caller's decimal precision or rounding cents.
        with localcontext() as context:
            context.prec = 2048
            return self._issues(data, columns, first, vertical, line_evidence)

    def _issues(self, data, columns, first, vertical, line_evidence):
        found, texts, numbers = [], {}, {}

        def read(name):
            if name not in texts:
                texts[name] = _text(data.get(name))
            return texts[name]

        def number(name):
            if name not in numbers:
                numbers[name] = _number(read(name), unit)
            return numbers[name]

        def amount(name):
            parsed = number(name)
            return parsed.value if parsed else None

        unit = ''
        if self._money or self._financial:
            # Paged rows share one schema. Standalone checks can have sparse or varying keys.
            if columns is not None and self._currency_names is None:
                self._currency_names = finance.currency_columns(columns)
            names = self._currency_names if columns is not None else finance.currency_columns(data)
            unit = finance.row_currency(data, names)

        def currency(index, rule):
            if index not in self._money:
                return ''
            result = unit
            for part in (rule['column'], *rule.get('parts', ())):
                parsed = number(part)
                if parsed:
                    result = finance.combine(result, parsed.unit)
            return result

        # First collect markers so row-wise sum rules can skip summary lines
        # with no component cells, independently of the order of the rules.
        markers, summaries = {}, set()
        if not vertical:
            for index, totals in self._totals.items():
                rule = self.rules[index]
                bucket = totals.update(rule, read(rule['label']), read(rule['column']), currency(index, rule))
                if bucket:
                    markers[index] = bucket
                    summaries.add(rule['column'])
        for index, rule in enumerate(self.rules):
            kind, column = rule['type'], rule['column']

            def warn(reason=0):
                found.append(self.catalog[index][reason].copy())

            if kind == 'subtotal':
                bucket = markers.get(index)
                if bucket is None:
                    continue
                actual = amount(column)
                if finance.combine(bucket.currency, currency(index, rule)) == finance.CONFLICT:
                    warn(2)
                elif bucket.invalid or not bucket.seen or actual is None:
                    warn()
                elif abs(bucket.amount - actual) > rule['tolerance']:
                    warn(1)
                continue
            if kind == 'installments':
                issue = self._installment_issues.get((self._row, index))
                if not vertical and issue is not None:
                    warn(issue)
                continue
            if columns is not None and column not in columns:
                if first and kind == 'required':
                    warn(1)
                continue
            raw = read(column)
            if kind in finance.OPERANDS:
                reason = finance.line_issue(rule, read, number, unit, evidence=line_evidence)
                if reason:
                    warn(finance.REASONS[kind].index(reason))
            elif kind == 'sum':
                if (not raw or column in summaries) and not any(read(name) for name in rule['parts']):
                    continue
                values, actual = [amount(name) for name in rule['parts']], amount(column)
                if currency(index, rule) == finance.CONFLICT:
                    warn(2)
                elif actual is None or None in values:
                    warn()
                elif abs(sum(values) - actual) > rule['tolerance']:
                    warn(1)
            elif not raw:
                if kind == 'required':
                    warn()
            elif kind == 'range':
                value = amount(column)
                if (value is None or ('min' in rule and value < rule['min'])
                        or ('max' in rule and value > rule['max'])):
                    warn()
            elif kind == 'date' and not _valid_date(raw, rule['format']):
                warn()
            elif kind == 'regex' and not rule['matcher'].matches(raw, self):
                warn()
        return found


def compile_rules(rules) -> RuleSet:
    """Validate the explicitly supplied definitions without retaining document data."""
    if not isinstance(rules, list) or len(rules) > 32:
        _invalid()
    validated = []
    for item in rules:
        rule = _validate(item)
        if rule in validated:
            _invalid()
        validated.append(rule)
    for rule in validated:
        if rule['type'] == 'regex':
            rule['matcher'] = _Pattern(rule['pattern'])
    return RuleSet(validated)


def effective_rule(rule, review_date=None):
    """Materialize the same installment cutoff used by the calculation, including implicit dates."""
    plain = dict(rule)
    tolerance = rule['tolerance']
    plain['tolerance'] = int(tolerance) if tolerance == tolerance.to_integral_value() else float(tolerance)
    if rule['type'] == 'installments' and 'as_of' not in rule:
        plain['as_of'] = review_date
    return plain


def freeze_finance(items, review_date, *, stored=False):
    """Reject unrelated rules and unknown keys. Do not archive patterns, names or client hashes."""
    if (not isinstance(review_date, str) or not _valid_date(review_date, 'YYYY-MM-DD')
            or not isinstance(items, list) or len(items) > 32
            or any(not isinstance(item, dict) or not isinstance(item.get('type'), str)
                   or item['type'] not in finance.OPERANDS for item in items)):
        _invalid()
    # Distinct inputs (today and a fixed date) may become identical when
    # frozen. Preserve selection indices without relaxing compile_rules.
    validated = [_validate(item) for item in items] if stored else compile_rules(items).rules
    rules = [effective_rule(rule, review_date) for rule in validated]
    if not rules:
        return None
    snapshot = dict(review_date=review_date, rules=rules)
    if not stored:
        snapshot['engine_version'] = finance.ENGINE_VERSION
    return snapshot


def load_finance_snapshot(task_id, version, raw, sha256):
    """Verify identity and canonical form before using any stored date, column or rule."""
    try:
        stored = json.loads(raw)
        checked = freeze_finance(stored['rules'], stored['review_date'], stored=True)
        # Preserve the original digest of pre-versioning snapshots, including on rollback.
        if 'engine_version' in stored:
            engine = stored['engine_version']
            if not isinstance(engine, str) or not re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]{1,6}){2}', engine):
                raise ValueError
            checked['engine_version'] = engine
        if (not checked or raw != finance.rule_json(dict(task_id=task_id, version=version, **checked))
                or finance.rule_sha256(checked) != sha256):
            raise ValueError
        return checked
    except (HTTPException, KeyError, TypeError, ValueError, RecursionError, ArithmeticError):
        raise HTTPException(409, 'The financial rule snapshot is damaged. Restore a verified backup.') from None


def replay_finance(snapshot):
    return RuleSet([_validate(rule) for rule in snapshot['rules']])
