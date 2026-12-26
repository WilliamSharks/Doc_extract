"""Financial labels and explicit currency evidence. No rate lookup or conversion."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP
from functools import lru_cache
from itertools import chain
import hashlib
import json
import re
import unicodedata


# Increment when a change can alter the outcome for the same ledger and rules.
# Mirror businessRules.engineVersion and append the reviewed golden results
# to test_quality_rules._ENGINE_PINS when making a calculation change.
ENGINE_VERSION = '1.3.0'


AMOUNT = re.compile(
    r'金额|价款|总额|价格|单价|总价|价税合计|合计金额|税额|'
    r'合同总额|退款后净额|折后净额|(?:折前|折后|折扣|折让|退款)额|'
    r'(?:应收|应付|实付|支付|含税|不含税|未税|税前|税后|订单|发票|合同|销售|总|退款|冲销|红冲|分期|付款|折前|折后|退款后)金额|'
    r'contracttotal|netafterrefund|(?:total|invoice|tax|gross|net|refund|discounted|instal{1,2}ment|payment|contract|taxinclusive|taxexclusive)?amount|'
    r'amountdue|amount(?:including|excluding)tax|price|unitprice|totalprice|subtotal|balance|cost')
_CURRENCY = {'币种', '币别', '货币', '货币代码', '结算币种', 'currency', 'currencycode', 'ccy'}
_CODES = {'人民币': 'CNY', '元': 'CNY', '¥': 'CNY', 'RMB': 'CNY', '美元': 'USD', '$': 'USD',
          '欧元': 'EUR', '€': 'EUR', '£': 'GBP', '日元': 'JPY', '日圆': 'JPY',
          '韩元': 'KRW', '₩': 'KRW', '科威特第纳尔': 'KWD', '巴林第纳尔': 'BHD'}
MONEY_CODE = r'CNY|RMB|USD|EUR|JPY|KRW|KWD|BHD|GBP'
PREFIX = rf'人民币|日元|韩元|{MONEY_CODE}|[¥$€£₩]'
SUFFIX = rf'日元|韩元|{MONEY_CODE}|[¥$€£₩元]'
_UNIT = re.compile(rf'^[+(-]?\s*({PREFIX})|({SUFFIX})\s*\)?$', re.I)
CONFLICT = '!'


def rule_json(value):
    """Stable UTF-8 representation for validated, date-resolved financial definitions."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))


def rule_sha256(value):
    return hashlib.sha256(rule_json(value).encode('utf-8')).hexdigest()


def _bindings(rule):
    kind = rule['type']
    optional = SCHEDULE_FIELDS if kind == 'installments' else ()
    return (kind, rule['column'], *(rule.get(k) for k in (*OPERANDS[kind], *optional)))


def _matched_rules(saved, current):
    """Match at most 32 normalized rules per side. Never guess between ambiguous candidates."""
    remaining = set(range(len(current)))
    matches = {}
    # Reordering and repeated rules with the same effective date do not change the computation.
    for i, rule in enumerate(saved):
        for j, other in enumerate(current):
            if j in remaining and rule == other:
                matches[i] = j
                remaining.remove(j)
                break
    # Prefer unchanged input bindings. Only use a target alone when it is unique on both sides.
    for key in (_bindings, lambda r: (r['type'], r['column'])):
        left = {}
        right = {}
        for i, rule in enumerate(saved):
            if i not in matches:
                left.setdefault(key(rule), []).append(i)
        for j in remaining:
            right.setdefault(key(current[j]), []).append(j)
        for identity, indices in left.items():
            candidates = right.get(identity, ())
            if len(indices) == len(candidates) == 1:
                matches[indices[0]] = candidates[0]
                remaining.remove(candidates[0])
    for i in range(len(saved)):
        yield i, matches.get(i)
    for j in sorted(remaining):
        yield None, j


def rule_changes(snapshot, current, review_date):
    """Compare validated effective settings only. Never expose ledger values or arbitrary column names."""
    result = []

    def record(field, before, after, kind=None, old=None, new=None):
        if before != after:
            result.append(dict(field=field, type=kind, snapshot_rule=old, current_rule=new, before=before, after=after))

    record('engine_version', snapshot.get('engine_version'), ENGINE_VERSION)
    record('review_date', snapshot['review_date'], review_date)
    saved = snapshot['rules']
    for i, j in _matched_rules(saved, current):
        if i is None:
            record('rule', None, True, current[j]['type'], i, j)
            continue
        if j is None:
            record('rule', True, None, saved[i]['type'], i, j)
            continue
        left, right = saved[i], current[j]
        kind = left['type']
        if _bindings(left) != _bindings(right):
            record('bindings', False, True, kind, i, j)
        defaults = {'tolerance': 0}
        if kind == 'installments':
            defaults.update(as_of=None, grace_days=0, grace_mode='calendar', holidays=[], workdays=[],
                            allocation='direct', precision={})
        elif kind in ('tax', 'discount'):
            defaults.update(rounding='HALF_UP', precision={})
        for field, default in defaults.items():
            record(field, left.get(field, default), right.get(field, default), kind, i, j)
    return result


def label(name):
    key = unicodedata.normalize('NFKC', name).lower()
    key = re.sub(r'[\s_./:()*\[\]-]', '', key)
    return re.sub(r'(?:必填|required)$', '', key)


def field_key(name):
    return re.sub(rf'(?:万元|{SUFFIX})$', '', label(name), flags=re.I)


def currency_columns(columns):
    return tuple(name for name in columns if label(name) in _CURRENCY)


def money_rule(rule):
    names = (rule['column'], *rule.get('parts', ()))
    return any(AMOUNT.fullmatch(key) or key in ('paid', 'tax', '应收', '应付')
               for key in map(field_key, names))


def currency_code(value):
    if isinstance(value, dict):
        value = value.get('value')
    if value is None:
        return ''
    if not isinstance(value, str) or len(value) > 32:
        return CONFLICT
    code = unicodedata.normalize('NFKC', value).strip().upper()
    return _CODES.get(code, code)


def combine(left, right):
    """Track only a single unit or a conflict, independent of the number of rows."""
    if left and right and left != right:
        return CONFLICT
    return left or right


def row_currency(row, names):
    result = ''
    for name in names:
        result = combine(result, currency_code(row.get(name)))
    return result


def amount_currency(raw, *, row_unit=''):
    if not raw or len(raw) > 128:
        return ''
    match = _UNIT.search(unicodedata.normalize('NFKC', raw).replace('−', '-'))
    unit = (match[1] or match[2]) if match else ''
    return 'JPY' if unit == '¥' and row_unit == 'JPY' else currency_code(unit)


# Opt-in rules use named operands, so the business labels can be arbitrary.
OPERANDS = {'tax': ('base', 'rate'), 'discount': ('base', 'discount'),
            'refund': ('base', 'refund'), 'installments': ('contract', 'payment')}
MESSAGES = {
    'payment_id': ('请填写有效的付款流水号，最多 128 个字符。',
                   'Enter a valid payment ID of up to 128 characters.'),
    'duplicate_id': ('同一合同和币种内有重复的付款流水号，请逐笔核对。',
                     'Duplicate payment ID within this contract and currency. Check the receipts.'),
    'refund_ref': ('仅退款或红冲行须填写有效的原付款引用。单个流水号最多 128 个字符，单格引用文本最多 2048 个字符。',
                   'Only refunds and reversals require a valid reference. Use up to 128 characters per payment ID and 2048 per cell.'),
    'refund_list': ('请用逗号或分号分隔 1 至 16 个原付款流水号，每个最多 128 个字符，不能有空项。',
                    'Separate 1 to 16 original payment IDs with commas or semicolons. Each ID must be nonempty and at most 128 characters.'),
    'refund_duplicate': ('同一笔退款不能重复引用同一原付款，请删除重复流水号。',
                         'The same refund references a payment more than once. Remove duplicate IDs.'),
    'refund_total': ('退款超过所列付款的剩余可退总额，本笔未扣减。',
                     'The refund exceeds the combined available balance of the listed payments. Nothing was deducted.'),
    'refund_amount': ('指定冲减金额须为正数，最多 128 个字符。请用数字和小数点填写。',
                      'Use a positive amount of up to 128 characters with digits and an optional decimal point.'),
    'refund_precision': ('指定冲减金额的小数位超过当前币种精度，请核对金额和币种设置。',
                         'A specified refund amount has too many decimal places for this currency. Check the amount and currency settings.'),
    'refund_mixed': ('同一笔退款须全部指定冲减金额，或仅填写流水号，不能混用。',
                     'Specify an amount for every payment ID or use IDs only. Do not mix both modes in one refund.'),
    'refund_sum': ('指定冲减金额之和必须等于本笔退款总额，本笔未扣减。',
                   'The specified amounts must add up exactly to this refund. Nothing was deducted.'),
    'refund_scope': ('未找到唯一的已入账原付款。请核对流水号、入账顺序，禁止跨文件、合同或币种冲减。',
                     'No unique posted payment matches. Check the ID and posting order. Refunds must use the same file, contract and currency.'),
    'refund_excess': ('定向冲减超过所引付款的剩余金额，不能抵扣其他付款。',
                      'The refund exceeds the referenced payment balance. Other payments cannot cover it.'),
    'rounding1': ('税额相差不超过 0.1 个货币单位，请核对一位小数的舍入方式。',
                   'Tax differs by up to 0.1 currency units. Check one-decimal rounding.'),
    'rounding4': ('税额相差不超过 0.0001 个货币单位，请核对四位小数的舍入方式。',
                   'Tax differs by up to 0.0001 currency units. Check four-decimal rounding.'),
    'grace': ('付款宽限期已满，本期仍有欠付金额。请核对实付额及付款状态。',
               'The grace period has ended with an unpaid balance. Check the payment and status.'),
    'allocation': ('无法按到期顺序分摊。请核对各期计划额、到期日和非负实付额。',
                   'Cannot allocate payments in due-date order. Check each planned amount, due date and nonnegative payment.'),
    'payment_date': ('付款或退款日期缺失或无效，请填写实际交易日期。',
                     'Missing or invalid payment or refund date. Enter the actual transaction date.'),
    'double_refund': ('请核对冲销记录。负数付款和退款金额不能重复扣减。',
                      'Check the reversal. A negative payment and a refund amount cannot both be deducted.'),
    'over_refund': ('截至核对日，退款和冲销合计超过累计付款，请核对交易记录。',
                    'Refunds and credits exceed payments as of the review date. Check the transactions.'),
    'refund_record': ('退款或红冲状态需要负数付款或单列退款金额。',
                      'A refund or reversal status requires a negative payment or a separate refund amount.'),
    'rounding0': ('税额相差不超过 1 个货币单位，请核对整数舍入方式。',
                   'Tax differs by up to one currency unit. Check whole-unit rounding.'),
    'rounding3': ('税额相差不超过 0.001 个货币单位，请核对三位小数的舍入方式。',
                   'Tax differs by up to 0.001 currency units. Check three-decimal rounding.'),
    'overdue': ('本期已到期，仍有欠付金额。请核对实付额及付款状态。',
                 'This installment is due and has an unpaid balance. Check its payment and status.'),
    'schedule': ('无法确认分期计划，请核对到期日、付款状态及计划额。',
                  'Cannot verify the installment schedule. Check the due date, payment status and planned amount.'),
    'coverage': ('已付金额与待付计划合计不符，请核对合同总额及各期计划。',
                  'Payments and outstanding installments do not match the contract total. Check the schedule.'),
    'overpaid': ('累计实付超过合同总额，请核对重复付款或冲销。',
                  'Payments exceed the contract total. Check for duplicate payments or missing credits.'),
    'invalid': ('请核对金额及比例，税率请用 13% 或 0.13 这样的格式。',
                 'Check amounts and rates. Enter a tax rate as 13% or 0.13.'),
    'currency': ('币种缺失或冲突。请填写统一币种，或为每笔金额注明币种。',
                  'Currency is missing or conflicting. Specify one currency for the row or label each amount.'),
    'tax': ('税额超出允许误差，请核对未税金额和税率。',
             'Tax exceeds the allowed difference. Check the taxable amount and rate.'),
    'rounding': ('税额存在一分钱以内的舍入尾差，请核对舍入口径。',
                  'Tax differs by up to one cent after rounding. Check the rounding method.'),
    'discount': ('折后金额与原额减去折扣或折让后的金额不符。',
                  'The discounted amount differs from the original less the discount or allowance.'),
    'refund': ('退款后净额与原额减去退款绝对值后的金额不符。',
                'The net amount differs from the original less the absolute refund.'),
    'excess': ('请核对原额和扣减额。折扣或退款不能超过原额。',
                'Check the original and deduction. A discount or refund cannot exceed the original.'),
    'payment': ('请核对合同编号、分期付款金额和合同总额的格式。',
                 'Check the contract ID, installment payment and contract total.'),
    'total': ('同一合同及币种下的合同总额缺失或相互矛盾。',
               'The contract total is missing or inconsistent for this contract and currency.'),
    'installments': ('分期累计付款与合同总额不符，请核对本文件中同币种的付款与冲销。',
                      'Installment payments do not match the contract total. Check payments and credits in this currency and file.'),
    'values': ('请填写有效的金额，折扣可用非负金额或百分比。',
                'Enter valid amounts. A discount can be a nonnegative amount or a percentage.'),
}
REASONS = {
    'tax': ('invalid', 'currency', 'rounding', 'tax', 'rounding0', 'rounding3', 'rounding1', 'rounding4'),
    'discount': ('values', 'currency', 'excess', 'discount'),
    'refund': ('values', 'currency', 'excess', 'refund'),
    'installments': ('payment', 'currency', 'total', 'installments', 'overdue', 'schedule', 'coverage', 'overpaid',
                     'grace', 'allocation', 'payment_date', 'double_refund', 'over_refund', 'refund_record',
                     'payment_id', 'duplicate_id', 'refund_ref', 'refund_scope', 'refund_excess',
                     'refund_list', 'refund_duplicate', 'refund_total', 'refund_amount', 'refund_precision',
                     'refund_mixed', 'refund_sum'),
}
ROUNDING = {'HALF_UP': ROUND_HALF_UP, 'HALF_EVEN': ROUND_HALF_EVEN}
_PLACES = {'JPY': 0, 'KRW': 0, 'KWD': 3, 'BHD': 3}
_QUANTA = tuple(Decimal((0, (1,), -places)) for places in range(5))


@dataclass(frozen=True, slots=True)
class Number:
    value: Decimal
    percent: bool
    unit: str


@lru_cache(maxsize=256)
def _header_unit(name, yen=False):
    name = label(name)
    if name.endswith('万元'):
        return CONFLICT  # Scaling ten-thousands is not implicit.
    match = re.search(rf'({SUFFIX})$', name, re.I)
    if yen and match and match[1] == '¥':
        return 'JPY'
    return currency_code(match[1]) if match else ''


def common_unit(row_unit, amounts):
    """Require a row unit or explicit evidence on *each* monetary input."""
    unit = row_unit
    for name, amount in amounts:
        own = combine(_header_unit(name, row_unit == 'JPY'), amount.unit)
        if not row_unit and not own:
            return ''
        unit = combine(unit, own)
    return unit if re.fullmatch('[A-Z]{3}', unit) else ''


def currency_places(rule, unit):
    return rule.get('precision', {}).get(unit, _PLACES.get(unit, 2))


def line_issue(rule, read, number, row_unit, *, evidence=None):
    kind, column = rule['type'], rule['column']
    base, operand = (rule[key] for key in OPERANDS[kind])
    if not any(read(key) for key in (column, base, operand)):
        return None
    actual, original, change = number(column), number(base), number(operand)
    invalid = 'invalid' if kind == 'tax' else 'values'
    if not actual or not original or not change or actual.percent or original.percent:
        return invalid
    amounts = [(column, actual), (base, original)]
    is_rate = kind == 'tax' or (kind == 'discount' and change.percent)
    if is_rate:
        if change.unit or not 0 <= change.value <= 1:
            return invalid
    elif change.percent or (kind == 'discount' and change.value < 0):
        return invalid
    else:
        amounts.append((operand, change))
    unit = common_unit(row_unit, amounts)
    if not unit:
        return 'currency'
    places = currency_places(rule, unit)
    quantum = _QUANTA[places]
    rounding = ROUNDING[rule.get('rounding', 'HALF_UP')]
    if kind == 'tax':
        expected = (original.value * change.value).quantize(quantum, rounding=rounding)
    elif original.value < 0 or (not is_rate and abs(change.value) > original.value):
        return 'excess'
    elif is_rate:
        expected = (original.value * (1 - change.value)).quantize(quantum, rounding=rounding)
    else:
        expected = original.value - abs(change.value)
    # Keep exact amounts observable even for accepted differences. Ordinary
    # reviews do not materialize or retain these additional decimal strings.
    if evidence is not None:
        evidence.append(f'{unit} {_money(expected)}')
    difference = abs(actual.value - expected)
    if difference <= rule['tolerance']:
        return None
    if kind == 'tax' and difference <= quantum:
        return 'rounding' if places == 2 else f'rounding{places}'
    return kind


SCHEDULE_FIELDS = {
    'due': set('到期日 到期日期 付款到期日 应付日期 应付款日期 计划付款日 duedate paymentduedate installmentdue due'.split()),
    'status': set('付款状态 支付状态 结算状态 分期状态 状态 paymentstatus installmentstatus status'.split()),
    'planned': set('计划额 计划金额 本期应付 本期应付金额 应付金额 应付额 本期计划额 planned plannedamount scheduledamount amountdue'.split()),
    # Explicit bindings only. Existing sheets can contain refund or payment
    # date columns unrelated to a previously configured installment rule.
    'payment_date': frozenset(),
    'refund': frozenset(),
    'payment_id': frozenset(),
    'refund_ref': frozenset(),
}
_STATES = {
    'paid': set('已付 已支付 已付款 已结清 已完成 结清 paid settled completed fullypaid '
                 '提前付款 提前支付 提前付清 预付款 已预付 预付 prepaid paidinadvance earlypayment advancepayment '
                 '已付清 付清 已全额支付 已全额付款 已结算 已收款 已到账 已支付全款 已清偿 '
                 '已结款 paidinfull paidoff fullysettled settledinfull paymentreceived paymentcomplete paymentcompleted cleared'.split()),
    'due': set('到期 已到期 逾期 已逾期 已到期未付 到期未付 逾期未付 欠付 到期欠付 overdue due pastdue '
                '已逾期未付 到期未支付 到期未付款 已到期未付款 已到期未支付 逾期未付款 逾期未支付 逾期欠付 已拖欠 '
                '拖欠 到期应付 pastdueunpaid overdueunpaid inarrears delinquent paymentoverdue pastduedate dueandunpaid'.split()),
    'future': set('未到期 尚未到期 未到期计划 notdue notyetdue upcoming future '
                   '未届期 尚未届期 未到付款日 未到期未付 即将到期 未来应付 '
                   'notdueyet duesoon futuredue upcomingpayment notmatured'.split()),
    'pending': set('待付 未付 待支付 未支付 未付款 计划 计划中 pending planned scheduled unpaid outstanding '
                    '待付款 待结算 待支付款 未结清 未结算 尚未支付 尚未付款 尚未付 待收款 未付清 '
                    '计划付款 计划支付 awaitingpayment pendingpayment paymentpending notpaid unpaidbalance tobepaid open'.split()),
    'partial': set('部分付款 部分支付 部分已付 部分付 partial partiallypaid '
                    '部分付清 已部分支付 已部分付款 已付部分 部分结清 部分结算 部分已付款 部分已支付 '
                    '部分到账 partpaid partlypaid partialpayment partiallysettled paidinpart partiallycompleted'.split()),
}
_STATUS = {word: state for state, words in _STATES.items() for word in words}
_REFUND_STATES = frozenset('退款 已退款 退回 已退回 退费 已退费 红冲 已红冲 冲销 已冲销 退款冲销 '
                           'refund refunded reversal reversed credit credited creditnote'.split())


def schedule_fields(rule, columns):
    """Resolve explicit bindings first. Ambiguous automatic matches need review."""
    used = {rule[key] for key in ('column', 'contract', 'payment', *SCHEDULE_FIELDS) if key in rule}
    fields = {}
    for key, aliases in SCHEDULE_FIELDS.items():
        if key in rule:
            if rule[key] not in columns:
                return None
            fields[key] = rule[key]
        elif aliases:
            matches = [name for name in columns if name not in used and label(name) in aliases]
            if len(matches) > 1:
                return None
            if matches:
                fields[key] = matches[0]
    return fields


_DATE = re.compile(r'(\d{4})([-/.])(\d{1,2})\2(\d{1,2})(?:[ T](?:[01]?\d|2[0-3]):[0-5]\d'
                   r'(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?', re.ASCII)
_COMPACT = re.compile(r'(\d{4})(\d\d)(\d\d)', re.ASCII)
_CHINESE = re.compile(r'(\d{4})年(\d{1,2})月(\d{1,2})日?', re.ASCII)


def calendar_day(text):
    """Use the displayed calendar date, without converting time zones."""
    parts = _DATE.fullmatch(text)
    short = None if parts else _COMPACT.fullmatch(text) or _CHINESE.fullmatch(text)
    if not parts and not short:
        return None
    try:
        return date(*map(int, parts.group(1, 3, 4) if parts else short.groups()))
    except ValueError:
        return None


def _overrides(rule):
    return tuple({date.fromisoformat(value).toordinal() for value in rule.get(field, ())}
                 for field in ('holidays', 'workdays'))


def _working(day, closed, opened):
    return day in opened or ((day - 1) % 7 < 5 and day not in closed)  # ordinal 1 was a Monday


def warning_cutoff(as_of, rule):
    """Latest due ordinal whose grace has ended, calculated once per rule.

    Count the days *after* a due date through the check date. Walking back
    over at most 365 workdays and 366 closures avoids scanning one calendar
    per row. Ordinals below 1 mean no representable date is overdue yet.
    """
    remaining = rule.get('grace_days', 0)
    day = as_of.toordinal()
    if not remaining or rule.get('grace_mode') != 'business':
        return day - remaining
    closed, opened = _overrides(rule)
    while remaining and day > 0:
        if _working(day, closed, opened):
            remaining -= 1
        day -= 1
    return day


def grace_deadline(due, rule):
    """Walk forward only for visible audit rows. Report overrides that changed the count."""
    holidays, workdays = [], []
    if due is None:
        return None, holidays, workdays
    day, remaining = due.toordinal(), rule.get('grace_days', 0)
    if rule.get('grace_mode') == 'business' and remaining:
        closed, opened = _overrides(rule)
        while remaining and day < date.max.toordinal():
            day += 1
            if _working(day, closed, opened):
                remaining -= 1
                if (day - 1) % 7 >= 5:
                    workdays.append(date.fromordinal(day).isoformat())
            elif (day - 1) % 7 < 5:
                holidays.append(date.fromordinal(day).isoformat())
    else:
        day += remaining
        remaining = 0
    deadline = date.fromordinal(day).isoformat() if not remaining and day <= date.max.toordinal() else None
    return deadline, holidays, workdays


@dataclass(frozen=True, slots=True)
class Posting:
    day: int
    payment_id: str | None
    gross: Decimal
    refund_ref: str | None
    credit: Decimal


_REF_SEPARATOR = re.compile('[,;，；]')
_REF_AMOUNT = re.compile(r'[0-9]+(?:\.[0-9]+)?')
MAX_REFERENCES = 16
# Match String.trim() in the editor, including the byte order mark.
TEXT_SPACE = ' \t\n\r\f\v\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'


def reference_parts(text):
    return [part.strip(TEXT_SPACE) for part in _REF_SEPARATOR.split(text, maxsplit=MAX_REFERENCES)]


def reference_assignment(part):
    """Split at the final operator so IDs like '=A-01' remain usable."""
    at = max(part.rfind(':'), part.rfind('='))
    if at <= 0:
        return part, None
    return part[:at].rstrip(TEXT_SPACE), part[at + 1:].lstrip(TEXT_SPACE)


class TargetedLedger:
    """One file, rule, contract and currency. Never fall back to another receipt."""

    def __init__(self):
        self.receipts = {}
        self.credits = []
        self.errors = {}

    def add(self, row, posting):
        key, ref = posting.payment_id, posting.refund_ref
        if posting.gross:
            if not key:
                self.errors[row] = 'payment_id'
            elif key in self.receipts:
                # All occurrences are ambiguous, even if a refund sorts before
                # the second occurrence. Exclude future receipts before this pass.
                if first := self.receipts[key]:
                    self.errors[first[1]] = 'duplicate_id'
                self.errors[row] = 'duplicate_id'
                self.receipts[key] = None
            else:
                self.receipts[key] = posting.day, row, posting.gross
        if posting.credit and ref:
            self.credits.append((posting.day, row, ref, posting.credit))
        elif posting.credit or ref != '':
            self.errors.setdefault(row, 'refund_ref')

    def _targets(self, ref, places):
        # Existing identifiers may themselves contain punctuation. Exact
        # matches at both levels, including ambiguous or later receipts, win.
        refs = [ref] if ref in self.receipts else reference_parts(ref)
        if len(refs) > MAX_REFERENCES:
            return None, 'refund_list'
        targets = []
        for part in refs:
            key, raw = (part, None) if part in self.receipts else reference_assignment(part)
            if not key or len(key.encode('utf-16-le')) > 256:
                return None, 'refund_list' if len(refs) > 1 else 'refund_ref'
            requested = None
            if raw is not None:
                if len(raw) > 128 or not _REF_AMOUNT.fullmatch(raw):
                    return None, 'refund_amount'
                requested = Decimal(raw)
                if not requested:
                    return None, 'refund_amount'
                # Check textual scale before normalization. Never round to fit.
                if len(raw.partition('.')[2]) > places:
                    return None, 'refund_precision'
            targets.append((key, requested))
        if len({value is None for _, value in targets}) > 1:
            return None, 'refund_mixed'
        if len({key for key, _ in targets}) != len(targets):
            return None, 'refund_duplicate'
        return targets, None

    def _apply(self, day, row, ref, amount, places, record):
        targets, error = self._targets(ref, places)
        if error:
            return error
        explicit = targets[0][1] is not None
        # Validate even unused tail references. Stage up to 16 deductions
        # locally so a bad target or shortfall cannot affect later refunds.
        deductions = []
        for key, requested in targets:
            source = self.receipts.get(key)
            if not source or source[:2] > (day, row):
                return 'refund_scope'
            debit = requested if explicit else min(amount, source[2])
            if debit > source[2]:
                return 'refund_excess'
            if debit:
                deductions.append((key, source, debit))
                amount -= debit
        if amount:
            if explicit:
                return 'refund_sum'
            return 'refund_total' if len(targets) > 1 else 'refund_excess'
        for key, (posted, index, before), debit in deductions:
            self.receipts[key] = posted, index, before - debit
        if record:
            record(row, len(targets) == 1, deductions, explicit)
        return None

    def reconcile(self, *, places, record=None):
        """Resolve each credit once. Tolerance cannot authorize an overdraft."""
        self.credits.sort()
        for day, row, ref, amount in self.credits:
            error = self._apply(day, row, ref, amount, places, record)
            if error:
                self.errors.setdefault(row, error)
        self.credits.clear()
        return self.errors


@dataclass(frozen=True, slots=True)
class Payment:
    paid: Decimal
    due: Decimal = Decimal(0)
    future: Decimal = Decimal(0)
    unknown_balance: bool = False
    overdue: bool = False
    plan: tuple[int, Decimal, bool] | None = None
    posting: Posting | None = None


def _schedule(status, due, as_of, *, allow_refund=False):
    token = label(status) if status else ''
    state = 'refund' if allow_refund and token in _REFUND_STATES else _STATUS.get(token) if status else ''
    day = calendar_day(due) if due else None
    if state is None or (due and not day):
        return None, None
    if (state == 'due' and day and day > as_of) or (state == 'future' and day and day <= as_of):
        return None, None
    return state, day


def fifo_payment(actual, planned, status, due, as_of, *, payment_date=None, refund=None, identifiers=None):
    """Return a plan and/or net receipt. None for a binding means it was omitted.

    A separate future transaction has no effect on this statement, including
    the location of its final finding. A plan on the same row is still due.
    """
    ledger = identifiers is not None or payment_date is not None or refund is not None
    state, day = _schedule(status, due, as_of, allow_refund=ledger)
    if state is None:
        return None, 'schedule'
    paid = actual or Decimal(0)
    if (not ledger and paid < 0) or (planned is not None and planned < 0):
        return None, 'allocation'
    if paid < 0 and refund:
        return None, 'double_refund'
    if state == 'refund' and paid >= 0 and not refund:
        return None, 'refund_record'
    transaction = bool(paid or refund)
    posted = None
    if payment_date is not None and (payment_date or transaction):
        posted = calendar_day(payment_date)
        if posted is None:
            return None, 'payment_date'
    future = posted is not None and posted > as_of
    net = Decimal(0) if future else paid - abs(refund) if refund else paid
    posting = None
    if identifiers is not None and not future and (transaction or identifiers[1] != ''):
        payment_id, ref = identifiers
        posting = Posting(posted.toordinal() if posted else 0, payment_id if paid > 0 else '',
                          max(paid, Decimal(0)), ref, abs(refund or min(paid, Decimal(0))))
    if not planned:
        # A separate receipt does not add another installment to the plan.
        if not transaction or day or state not in ('', 'paid', 'partial', 'refund'):
            return None, 'allocation'
        return (None if future else Payment(net, posting=posting)), None
    if not day:
        return None, 'allocation'
    return Payment(net, plan=(day.toordinal(), planned, state == 'paid' and not future), posting=posting), None


def classify_payment(actual, planned, status, due, as_of, tolerance, grace_days=0, *, cutoff=None):
    """Separate actuals from outstanding amounts without guessing a missing plan."""
    state, day = _schedule(status, due, as_of)
    if state is None:
        return None
    if state == 'partial' and (planned is None or actual is None or not day or not 0 < actual < planned):
        return None
    if state == 'paid':
        if actual is None or (planned is not None and abs(actual - planned) > tolerance):
            return None
        return Payment(actual)

    # A lone signed amount is an actual payment on a plain ledger. With a
    # pending status or a future date it represents a scheduled installment.
    future = state == 'future' or bool(day and day > as_of)
    due_now = state == 'due' or bool(day and not future)
    if planned is None and not state and actual is not None and (not future or actual < 0):
        if not due_now or actual:
            return Payment(actual)
    if not future and not due_now and not state and planned is None:
        return None
    paid = actual if planned is not None and actual is not None else Decimal(0)
    target = planned if planned is not None else actual
    if target is not None and (target < 0 or paid < 0 or paid - target > tolerance):
        return None
    outstanding = max(Decimal(0), (target or Decimal(0)) - paid)
    unknown = planned is None and not target
    if not due_now and not future and state != 'pending' and outstanding:
        return None
    if due_now:
        # Grace delays the warning only. Keep the full balance in the contract.
        if cutoff is None:
            cutoff = as_of.toordinal() - grace_days
        warn = day is None or day.toordinal() <= cutoff
        return Payment(paid, due=outstanding, unknown_balance=unknown,
                       overdue=warn and (unknown or outstanding > tolerance))
    return Payment(paid, future=outstanding, unknown_balance=unknown)


@dataclass(slots=True)
class Installments:
    """One accumulator per contract and currency. A repeated total is a declaration."""
    last: int = 0
    paid: Decimal = Decimal(0)
    due: Decimal = Decimal(0)
    future: Decimal = Decimal(0)
    unknown_balance: bool = False
    declared: Decimal | None = None
    inconsistent: bool = False
    plans: list[tuple[int, int, Decimal, bool]] | None = None

    def add(self, index, payment, total):
        self.last = index
        self.paid += payment.paid
        self.due += payment.due
        self.future += payment.future
        self.unknown_balance |= payment.unknown_balance
        if payment.plan:
            due, amount, settled = payment.plan
            self.plans.append((due, index, amount, settled))
        if total is not None:
            if self.declared is not None and self.declared != total:
                self.inconsistent = True
            self.declared = total

    def distribution(self, cutoff, tolerance, overdue_reason):
        """One common pass for checks and audit details, ordered by due date and source row."""
        if self.paid < -tolerance:
            return  # Only the net credit can be established, not individual balances.
        available = max(Decimal(0), self.paid)
        self.plans.sort()
        for day, row, amount, settled in self.plans:
            applied = min(available, amount)
            available -= applied
            balance = amount - applied
            reason = None
            if balance > tolerance:
                if settled:
                    reason = 'schedule'
                elif day <= cutoff:
                    reason = overdue_reason
            yield day, row, amount, applied, balance, reason

    def allocate(self, cutoff, tolerance, overdue_reason):
        """Apply each payment once, in due-date then source-row order."""
        for _, row, _, _, _, reason in self.distribution(cutoff, tolerance, overdue_reason):
            if reason:
                yield row, reason

    def issue(self, tolerance, scheduled):
        if self.plans is not None and self.paid < -tolerance:
            return 'over_refund'
        if self.plans == []:
            return 'allocation'
        if self.inconsistent or self.declared is None:
            return 'total'
        if scheduled and self.paid - self.declared > tolerance:
            return 'overpaid'
        if self.plans is not None:
            # An excess payment must not conceal a missing plan row.
            gap = self.declared - sum(amount for _, _, amount, _ in self.plans)
        else:
            gap = self.declared - self.paid - self.due - self.future
        if abs(gap) > tolerance and not (gap > 0 and self.unknown_balance):
            if scheduled:
                return 'coverage'
            return 'installments'
        return None


def _money(value):
    """Exact decimal strings keep fractional credits intact across JSON and JavaScript."""
    if value is None:
        return None
    if not value:
        return '0'
    text = format(value, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


class InstallmentAudit:
    """An on-demand page for one ledger. Only explicitly selected payment references are displayed."""

    def __init__(self, request, rule, as_of, cutoff, offset, limit, *, report=None, display_id=None):
        self.rule, self.as_of, self.cutoff = rule, as_of, cutoff
        self.fifo = rule.get('allocation') == 'fifo'
        self.report = report
        self.links = report is not None or request.get('view') == 'allocations'
        # Each report uses one rule. Repeated dates can reuse their holiday
        # calculation without retaining any ledger values between requests.
        self.deadline = lru_cache(maxsize=64)(lambda day: grace_deadline(day, rule))
        self.window = range(offset, offset + limit)
        self.group = Installments(plans=[] if self.fifo else None)
        self.count = self.total = 0
        self.rows = {}
        self.transactions = []
        self.targeted = TargetedLedger() if 'payment_id' in rule else None
        self.refund_target = None
        self.refund_options = request if request.get('view') == 'refunds' else None
        self.display_id = display_id
        self.payment_ids = {}
        self.gross = self.refund = self.due = self.unpaid = self.overdue = Decimal(0)
        self.has_plan = self.unknown = self.included = False
        self.finding = None
        self.header = dict(row=request['row'], rule=request['rule'], view=request.get('view', 'entries'),
                           allocation=rule.get('allocation', 'direct'), as_of=as_of.isoformat(),
                           grace_mode=rule.get('grace_mode', 'calendar'), grace_days=rule.get('grace_days', 0),
                           offset=offset, limit=limit)
        if self.targeted:
            self.header['targeted'] = True

    def invalid(self, reason, currency=None):
        # A malformed receipt can alter every installment. Never display a partial sum as definitive.
        return dict(self.header, currency=currency, gross=None, refund=None, paid=None, due=None,
                    unpaid=None, overdue=None, reason=reason, entries=[], total=0)

    def _link(self, payment, plan, amount):
        if self.report is not None or self.total in self.window:
            item = dict(payment_row=payment, plan_row=plan, amount=_money(amount))
            if self.targeted:
                item['payment_id'] = self._id(self.payment_ids[payment])
            if self.report is not None:
                self.report.link(item)
            else:
                self.rows[self.total] = item
        self.total += 1

    def _id(self, value):
        if not value:
            return None
        return self.display_id(self.rule, value) if self.display_id else value

    def _plan(self, row, day, amount, applied, balance, state=''):
        self.has_plan = True
        if self.report is not None:
            self.report.plan(row, _money(applied), _money(balance))
        elif row in self.rows and not self.links:
            self.rows[row].update(allocated=_money(applied), balance=_money(balance))
        if not day and state not in ('due', 'future'):
            self.unknown = True
        if state == 'due' or (day and day <= self.as_of.toordinal()):
            self.due += amount
            self.unpaid += balance
            if not day or day <= self.cutoff:
                self.overdue += balance

    def _flag(self, row, reason):
        # Prefer the selected row's own warning. Otherwise show the first
        # warning in the ledger, keeping a specific finding over a group total.
        selected = self.header['row']
        if not reason or (self.finding and self.finding[0] == selected):
            return
        if self.finding is None or row == selected or row < self.finding[0]:
            self.finding = row, reason

    def add(self, row, entry, total, *, actual, target, status, due, posted, refund):
        """Retain only visible entries, FIFO plans and (for the links view) nonzero receipts and credits."""
        if self.header['view'] == 'refunds':
            self.count += 1
            if entry and entry.posting and self.targeted:
                self.targeted.add(row, entry.posting)
                if row == self.header['row'] and entry.posting.credit:
                    self.refund_target = entry.posting
            return
        day = calendar_day(due) if due else None
        recorded = calendar_day(posted) if posted else None
        included = recorded is None or recorded <= self.as_of
        zero = Decimal(0)
        net = entry.paid if entry else zero
        receipt = (actual or zero) if self.fifo else net
        gross = max(receipt, zero)
        credit = abs(refund or zero) + max(-receipt, zero)
        if included:
            self.gross += gross
            self.refund += credit
        if entry:
            self.group.add(row, entry, total)
            self.included = True
        if self.fifo:
            planned = target or None
            if self.targeted:
                if entry and entry.posting:
                    self.targeted.add(row, entry.posting)
            elif self.links and net:
                self.transactions.append((recorded.toordinal() if recorded else 0, row, net))
        else:
            # In a single-column schedule a pending amount can be a plan, not a receipt.
            planned = target if target is not None else (entry.due or entry.future or None)
            if planned is None and day and net > 0:
                # A dated, settled single-column installment contributes to
                # both sides of the schedule. Undated receipts prove no due date.
                planned = net
        if self.report is not None or (not self.links and self.total in self.window):
            deadline, holidays, workdays = self.deadline(day)
            detail = dict(row=row, date=recorded.isoformat() if recorded else None,
                          gross=_money(gross), refund=_money(credit), net=_money(net), included=included,
                          due_date=day.isoformat() if day else None, deadline=deadline,
                          planned=_money(planned), allocated=None, balance=None,
                          holidays=holidays, workdays=workdays)
            if self.targeted:
                tx = entry.posting if entry else None
                detail.update(payment_id=self._id(tx.payment_id) if tx else None,
                              refund_ref=self._id(tx.refund_ref) if tx else None,
                              refund_payment_row=None, refund_splits=[])
            if self.report is not None:
                self.report.entry(detail)
            else:
                self.rows[row] = detail
        if not self.links:
            self.total += 1
        self.count += 1
        if self.fifo:
            return
        if entry.unknown_balance:
            self.unknown = True
        if entry.overdue:
            self._flag(row, 'grace' if self.header['grace_days'] and day else 'overdue')
        if planned is not None and planned < 0:
            # A legacy paid row can record a signed reversal in both columns.
            # It reduces receipts but cannot establish a negative obligation.
            self.unknown = True
        elif planned is not None:
            applied = max(zero, min(planned, net))
            self._plan(row, day.toordinal() if day else None, planned, applied, planned - applied,
                       _STATUS.get(label(status), ''))
            if self.links and applied:
                self._link(row, row, applied)

    def _remaining_receipts(self):
        """Reconcile credits in posting order before allocating the surviving receipts."""
        # Each transaction is already net of its same-row refund. A separate
        # credit consumes the most recent available receipts first. Carry any
        # excess credit forward. This cannot establish actual bank references.
        # The consumed prefix doubles as a stack. Each transaction pushes at
        # most one balance, so the pass after sorting stays linear.
        ledger = self.transactions
        ledger.sort()
        if self.targeted:
            return iter(ledger)  # Only reconciled, nonzero balances enter this stream.
        size = 0
        credit = Decimal(0)
        for day, row, amount in ledger:
            balance = amount - credit
            while balance < 0 and size:
                size -= 1
                day, row, previous = ledger[size]
                balance += previous
            if balance > 0:
                ledger[size] = day, row, balance
                size += 1
                credit = Decimal(0)
            else:
                credit = -balance
        del ledger[size:]
        return iter(ledger)

    def _distribute(self):
        stream = self._remaining_receipts()
        left = Decimal(0)
        overdue = 'grace' if self.header['grace_days'] else 'overdue'
        plans = self.group.distribution(self.cutoff, self.rule['tolerance'], overdue)
        for day, row, amount, applied, balance, reason in plans:
            self._plan(row, day, amount, applied, balance)
            self._flag(row, reason)
            while self.links and applied:
                if not left:
                    _, source, left = next(stream)
                part = min(left, applied)
                self._link(source, row, part)
                left -= part
                applied -= part

    def _refund(self, row, single, deductions, explicit):
        # Paged views retain the visible entries only. Export stages each
        # refund independently since posting order may differ from row order.
        if self.report is None and row not in self.rows:
            return
        parts = [dict(payment_id=self._id(key), payment_row=index, amount=_money(debit),
                      before=_money(before), after=_money(before - debit))
                 for key, (_, index, before), debit in deductions]
        if explicit:
            for part in parts:
                part['requested'] = part['amount']
        values = dict(refund_payment_row=parts[0]['payment_row'] if single else None, refund_splits=parts)
        if self.report is not None:
            self.report.refund(row, values)
        else:
            self.rows[row].update(values)

    def _refund_choices(self, currency):
        """Reserve the actual debits of every *other* credit, including later ones."""
        target, row = self.refund_target, self.header['row']
        if target is None:
            return self.invalid('refund_ref', currency)
        selected = {}
        explicit = False

        def capture(index, single, deductions, specified):
            nonlocal explicit
            if index == row:
                explicit = specified
                selected.update((key, debit) for key, _, debit in deductions)

        places = currency_places(self.rule, currency)
        errors = self.targeted.reconcile(places=places, record=capture)
        # A missing or invalid reference on the edited credit can be repaired.
        # Never offer balances from an otherwise incomplete ledger.
        for index, reason in errors.items():
            if index != row or reason in ('payment_id', 'duplicate_id'):
                return self.invalid(reason, currency)
        receipts = self.targeted.receipts
        options = self.refund_options
        search = options.get('search', '').strip().casefold()
        available_only = options.get('available_only', True)

        def public(key):
            return key != '[Redacted]' and not _REF_SEPARATOR.search(key) and self._id(key) == key

        if any(not public(key) for key in selected):
            return self.invalid('refund_scope', currency)

        def candidates(keys):
            for key in keys:
                day, index, balance = receipts[key]
                if (day, index) > (target.day, row) or (search and search not in key.casefold()):
                    continue
                available = balance + selected.get(key, 0)
                if (available or not available_only) and public(key):
                    yield key, index, available

        def item(key, index, available, amount):
            return dict(payment_id=key, payment_row=index, available=_money(available), selected=_money(amount))

        # Keep the existing debit pins on the first page irrespective of suggestions.
        ordered = chain(selected, (k for k in receipts if k not in selected))
        count, entries = 0, []
        for key, index, available in candidates(ordered):
            if count in self.window:
                entries.append(item(key, index, available, selected.get(key)))
            count += 1
        result = dict(self.header, currency=currency, refund_precision=places, refund=_money(target.credit),
                      explicit=explicit, reason=errors.get(row), entries=entries, total=count)
        if options.get('suggest'):
            # Receipt insertion order is file order. Never round a receipt up,
            # spend a fractional minor unit or return a partial replacement.
            remaining, parts = target.credit, []
            unit = Decimal(1).scaleb(-places)
            for key, index, available in candidates(receipts):
                amount = min(remaining, available).quantize(unit, rounding=ROUND_DOWN)
                if not amount:
                    continue
                parts.append(item(key, index, available, amount))
                remaining -= amount
                if not remaining or len(parts) == MAX_REFERENCES:
                    break
            result['suggestions'] = [] if remaining else parts
        return result

    def result(self, currency, scheduled):
        if self.header['view'] == 'refunds':
            return self._refund_choices(currency)
        if self.targeted:
            places = currency_places(self.rule, currency)
            errors = self.targeted.reconcile(places=places,
                                             record=self._refund if self.rows or self.report is not None else None)
            if errors:
                row = self.header['row']
                return self.invalid(errors[row if row in errors else min(errors)], currency)
            self.header['refund_precision'] = places
            if self.links:
                for key, receipt in self.targeted.receipts.items():
                    if receipt[2]:
                        self.transactions.append(receipt)
                        self.payment_ids[receipt[1]] = key
        if self.fifo:
            self._distribute()
        if self.included:
            self._flag(self.group.last, self.group.issue(self.rule['tolerance'], scheduled))
        known = self.has_plan and not self.unknown
        return dict(self.header, currency=currency, gross=_money(self.gross), refund=_money(self.refund),
                    paid=_money(self.group.paid), due=_money(self.due) if known else None,
                    unpaid=_money(self.unpaid) if known else None, overdue=_money(self.overdue) if known else None,
                    reason=self.finding[1] if self.finding else None, total=self.total, entries=list(self.rows.values()))
