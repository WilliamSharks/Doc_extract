"""Financial labels and explicit currency evidence. No rate lookup or conversion."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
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
          '欧元': 'EUR', '€': 'EUR', '£': 'GBP'}
_UNIT = re.compile(r'^[+(-]?\s*(人民币|CNY|RMB|USD|EUR|[¥$€£])|([¥$€£元]|CNY|RMB|USD|EUR)\s*\)?$', re.I)
CONFLICT = '!'


def label(name):
    key = unicodedata.normalize('NFKC', name).lower()
    key = re.sub(r'[\s_./:()*\[\]-]', '', key)
    return re.sub(r'(?:必填|required)$', '', key)


def field_key(name):
    return re.sub(r'(?:万元|元|cny|rmb|usd|eur|[¥$€£])$', '', label(name))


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


def amount_currency(raw):
    if not raw or len(raw) > 128:
        return ''
    match = _UNIT.search(unicodedata.normalize('NFKC', raw).replace('−', '-'))
    return currency_code(match[1] or match[2]) if match else ''


# Opt-in rules use named operands, so the business labels can be arbitrary.
OPERANDS = {'tax': ('base', 'rate'), 'discount': ('base', 'discount'),
            'refund': ('base', 'refund'), 'installments': ('contract', 'payment')}
MESSAGES = {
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
    'tax': ('invalid', 'currency', 'rounding', 'tax'),
    'discount': ('values', 'currency', 'excess', 'discount'),
    'refund': ('values', 'currency', 'excess', 'refund'),
    'installments': ('payment', 'currency', 'total', 'installments'),
}
CENT = Decimal('0.01')


@dataclass(frozen=True, slots=True)
class Number:
    value: Decimal
    percent: bool
    unit: str


@lru_cache(maxsize=256)
def _header_unit(name):
    name = label(name)
    if name.endswith('万元'):
        return CONFLICT  # Scaling ten-thousands is not implicit.
    match = re.search(r'(元|cny|rmb|usd|eur|[¥$€£])$', name)
    return currency_code(match[1]) if match else ''


def common_unit(row_unit, amounts):
    """Require a row unit or explicit evidence on *each* monetary input."""
    unit = row_unit
    for name, amount in amounts:
        own = combine(_header_unit(name), amount.unit)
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
    if not common_unit(row_unit, amounts):
        return 'currency'
    if kind == 'tax':
        expected = (original.value * change.value).quantize(CENT, rounding=ROUND_HALF_UP)
    elif original.value < 0 or (not is_rate and abs(change.value) > original.value):
        return 'excess'
    elif is_rate:
        expected = (original.value * (1 - change.value)).quantize(CENT, rounding=ROUND_HALF_UP)
    else:
        expected = original.value - abs(change.value)
    difference = abs(actual.value - expected)
    if difference <= rule['tolerance']:
        return None
    return 'rounding' if kind == 'tax' and difference <= CENT else kind


@dataclass(slots=True)
class Installments:
    """One accumulator per contract and currency. A repeated total is a declaration."""
    last: int = 0
    paid: Decimal = Decimal(0)
    declared: Decimal | None = None
    inconsistent: bool = False

    def add(self, index, payment, total):
        self.last = index
        self.paid += payment
        if total is not None:
            if self.declared is not None and self.declared != total:
                self.inconsistent = True
            self.declared = total

    def issue(self, tolerance):
        if self.inconsistent or self.declared is None:
            return 'total'
        if abs(self.paid - self.declared) > tolerance:
            return 'installments'
        return None
