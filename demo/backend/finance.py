"""Financial labels and explicit currency evidence. No rate lookup or conversion."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP
from functools import lru_cache
import re
import unicodedata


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
                     'grace', 'allocation', 'payment_date', 'double_refund', 'over_refund', 'refund_record'),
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


def line_issue(rule, read, number, row_unit):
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
    places = rule.get('precision', {}).get(unit, _PLACES.get(unit, 2))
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
    closed = {date.fromisoformat(value).toordinal() for value in rule.get('holidays', ())}
    opened = {date.fromisoformat(value).toordinal() for value in rule.get('workdays', ())}
    while remaining and day > 0:
        if day in opened or ((day - 1) % 7 < 5 and day not in closed):  # ordinal 1 was a Monday
            remaining -= 1
        day -= 1
    return day


@dataclass(frozen=True, slots=True)
class Payment:
    paid: Decimal
    due: Decimal = Decimal(0)
    future: Decimal = Decimal(0)
    unknown_balance: bool = False
    overdue: bool = False
    plan: tuple[int, Decimal, bool] | None = None


def _schedule(status, due, as_of, *, allow_refund=False):
    token = label(status) if status else ''
    state = 'refund' if allow_refund and token in _REFUND_STATES else _STATUS.get(token) if status else ''
    day = calendar_day(due) if due else None
    if state is None or (due and not day):
        return None, None
    if (state == 'due' and day and day > as_of) or (state == 'future' and day and day <= as_of):
        return None, None
    return state, day


def fifo_payment(actual, planned, status, due, as_of, *, payment_date=None, refund=None):
    """Return a plan and/or net receipt. None for a binding means it was omitted.

    A separate future transaction has no effect on this statement, including
    the location of its final finding. A plan on the same row is still due.
    """
    ledger = payment_date is not None or refund is not None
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
    if not planned:
        # A separate receipt does not add another installment to the plan.
        if not transaction or day or state not in ('', 'paid', 'partial', 'refund'):
            return None, 'allocation'
        return (None if future else Payment(net)), None
    if not day:
        return None, 'allocation'
    return Payment(net, plan=(day.toordinal(), planned, state == 'paid' and not future)), None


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

    def allocate(self, cutoff, tolerance, overdue_reason):
        """Apply each payment once, in due-date then source-row order."""
        if self.paid < -tolerance:
            return  # Only the net credit can be established, not individual balances.
        available = max(Decimal(0), self.paid)
        self.plans.sort()
        for day, row, amount, settled in self.plans:
            if available >= amount:
                available -= amount
                continue
            balance = amount - available
            available = Decimal(0)
            if balance > tolerance:
                if settled:
                    yield row, 'schedule'
                elif day <= cutoff:
                    yield row, overdue_reason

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
