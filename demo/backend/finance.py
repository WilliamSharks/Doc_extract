"""Financial labels and explicit currency evidence. No rate lookup or conversion."""
import re
import unicodedata


AMOUNT = re.compile(
    r'金额|价款|总额|价格|单价|总价|价税合计|合计金额|税额|'
    r'(?:应收|应付|实付|支付|含税|不含税|未税|税前|税后|订单|发票|合同|销售|总|退款|冲销|红冲|分期|付款)金额|'
    r'(?:total|invoice|tax|gross|net|refund|instal{1,2}ment|payment|contract|taxinclusive|taxexclusive)?amount|'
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
