"""Deterministic, one-to-one matching for spreadsheet and Word templates."""

from collections import defaultdict
from decimal import Decimal
from functools import lru_cache
import json
import re
import unicodedata

from fastapi import HTTPException

from backend import finance
from backend.excel_layout import number_styles


def is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def detail_rows(rows):
    """Keep empty positions for skip counts, rejecting malformed result sets."""
    if not isinstance(rows, list):
        return None
    empty = 0
    for row in rows:
        if row is None:
            empty += 1
        elif not isinstance(row, dict):
            return None
    if not empty:
        return rows
    if empty == len(rows):
        return None
    return [row if row is not None else {} for row in rows]


def normalize_header(value):
    """Ignore typography but retain units, percent signs and numeric suffixes."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    return "".join(c for c in text if c.isalnum() or c in "%‰$¥€£+")


# Only synonyms with the same business meaning belong in a group. In particular,
# price, quantity, amount, total and percentages must never match by substring.
_GROUPS = (
    ("序号", "行号", "No.", "S/N", "Row number"),
    ("编号", "ID", "Identifier"),
    ("姓名", "名称", "Name", "Full name"),
    ("员工姓名", "员工名", "Employee name"),
    ("工号", "员工编号", "Employee ID", "Staff ID"),
    ("部门", "Department", "Dept"),
    ("公司", "公司名称", "企业名称", "Company", "Company name"),
    ("客户", "客户名称", "客户姓名", "Customer", "Customer name", "Client name"),
    ("客户编号", "客户ID", "Customer ID", "Client ID"),
    ("联系人", "Contact", "Contact person"),
    ("电话", "联系电话", "电话号码", "Phone", "Phone number", "Tel", "Telephone"),
    ("手机", "手机号码", "手机号", "Mobile", "Mobile phone", "Mobile number"),
    ("邮箱", "邮件地址", "电子邮件", "电子邮箱", "Email", "Email address"),
    ("地址", "Address"),
    ("日期", "Date"),
    ("时间", "Time"),
    ("年份", "年度", "Year"),
    ("月份", "Month"),
    ("订单号", "订单编号", "Order ID", "Order No.", "Order number"),
    ("合同号", "合同编号", "Contract No.", "Contract number"),
    ("期次", "分期期次", "Installment", "Instalment", "Installment No.", "Installment number"),
    ("币种", "货币代码", "Currency", "Currency code", "CCY"),
    ("订单日期", "Order date"),
    ("发票号", "发票号码", "Invoice No.", "Invoice number"),
    ("品名", "产品名称", "商品名称", "产品", "商品", "Product", "Product name", "Item name"),
    ("产品编号", "产品编码", "商品编号", "Product ID", "Product code", "Item code"),
    ("项目名称", "项目", "Project name", "Project"),
    ("规格", "规格型号", "Specification", "Spec"),
    ("单位", "Unit"),
    ("数量", "Quantity", "Qty"),
    ("单价", "价格", "Unit price", "Price per unit", "Price"),
    ("金额", "Amount"),
    ("未税金额", "不含税金额", "Net amount", "Tax exclusive amount", "Amount excluding tax"),
    ("含税金额", "价税合计", "Gross amount", "Tax inclusive amount", "Amount including tax"),
    ("税额", "Tax amount"),
    ("退款金额", "Refund amount"),
    ("分期金额", "Installment amount", "Instalment amount"),
    ("总金额", "总额", "合计金额", "Total amount"),
    ("合计", "总计", "Total"),
    ("小计", "Subtotal"),
    ("省", "省份", "Province"),
    ("城市", "城市名称", "City", "City name"),
    ("地区", "区域", "Region"),
    ("国家", "Country"),
    ("门店", "门店名称", "Store", "Store name"),
    ("指标", "指标名称", "Metric", "Metric name"),
    ("数值", "值", "Value", "Metric value"),
    ("收入", "营收", "Revenue"),
    ("成本", "Cost"),
    ("利润", "Profit"),
    ("人口", "人口数", "Population"),
    ("上月", "Last month", "Previous month"),
    ("本月", "This month", "Current month"),
    ("备注", "说明", "Note", "Notes", "Remark", "Remarks"),
    ("来源工作表", "Source sheet"),
    ("来源页码", "Source page"),
    ("来源文件", "Source file"),
)
_ALIASES = {normalize_header(name): group[0] for group in _GROUPS for name in group}


def _meaning(label):
    text = unicodedata.normalize("NFKC", str(label))
    key = normalize_header(text)
    if key in _ALIASES:
        return (_ALIASES[key],)
    # Bilingual headings such as "金额 (Amount)" and grouped headings such as
    # "上月 / 收入" are common. A parent or unit must survive disambiguation.
    parts = [normalize_header(p) for p in re.split(r"[/|\n()【】\[\]]", text)]
    parts = [_ALIASES.get(p, p) for p in parts if p]
    if len(parts) > 1:
        return tuple(dict.fromkeys(parts))
    return (key,) if key else ()


def match_headers(targets, sources, *, details=None):
    """Return original keys only for unambiguous pairs, strongest matches first."""
    targets = tuple(dict.fromkeys(t for t in targets if normalize_header(t)))
    sources = tuple(dict.fromkeys(s for s in sources if normalize_header(s)))
    result = {}
    used = set()
    for stage, key in (("exact", str), ("normalized", normalize_header), ("synonym", _meaning)):
        remaining = defaultdict(list)
        candidates = defaultdict(list)
        for target in targets:
            if target not in result:
                remaining[key(target)].append(target)
        for source in sources:
            if source not in used:
                candidates[key(source)].append(source)
        for label, fields in remaining.items():
            matches = candidates.get(label, ())
            if len(fields) == len(matches) == 1:
                result[fields[0]] = matches[0]
                used.add(matches[0])
                if details is not None:
                    details[fields[0]] = (stage, [])
            elif details is not None and matches:
                for field in fields:
                    details.setdefault(field, ("ambiguous", matches[:20]))
        if len(result) == min(len(targets), len(sources)):
            break
    return result


INVALID_MAPPING = "Invalid field mapping. Refresh the preview and choose each source field at most once."


def parse_mapping(raw):
    """An absent field retains the automatic behaviour of older clients."""
    if raw is None or raw == "":
        return None

    def unique_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    try:
        from backend.api_security import JsonDepth
        if not isinstance(raw, str) or len(raw) > 1024 * 1024:
            raise ValueError
        JsonDepth().feed(raw.encode())
        mapping = json.loads(raw, object_pairs_hook=unique_keys)
    except (ValueError, TypeError, RecursionError):
        raise HTTPException(400, INVALID_MAPPING) from None
    if not isinstance(mapping, dict) or not all(isinstance(v, str) for v in mapping.values()):
        raise HTTPException(400, INVALID_MAPPING)
    return mapping


def mapping_preview(sources, targets, *, placeholders=(), rows=None):
    """Only field labels leave the server. Never include cell values or excerpts."""
    sources = list(dict.fromkeys(s for s in sources if isinstance(s, str) and s.strip()))
    targets = list(dict.fromkeys(t for t in targets if isinstance(t, str) and t.strip()))
    # Excel aligns records independently. A union alone can hide bilingual
    # sources or make two files with different headings look ambiguous.
    ordinary = [t for t in targets if t not in placeholders]
    variants = defaultdict(dict)
    ambiguous = defaultdict(dict)
    previous = None
    schemas = (row.keys() for row in rows) if rows is not None else (sources,)
    for schema in schemas:
        if not schema or schema == previous:
            continue
        previous = schema
        labels = {}
        pairs = match_headers(ordinary, schema, details=labels)
        for name in placeholders:
            pairs.update(match_headers([name], schema, details=labels))
        for name, source in pairs.items():
            variants[name][source] = labels[name][0]
        for name, (status, candidates) in labels.items():
            if status == "ambiguous":
                ambiguous[name].update(dict.fromkeys(candidates))

    choices = []
    for target in targets:
        found = variants[target]
        pending = ambiguous[target]
        source, status, candidates = "", "unmatched", []
        if pending or len(found) > 1:
            status = "ambiguous" if pending else "mixed"
            candidates = list({**found, **pending})[:20]
        elif found:
            source, status = next(iter(found.items()))
        choices.append({"target": target, "source": source, "status": status, "candidates": candidates})
    return {"sources": sources, "targets": choices}


def apply_mapping(rows, targets, mapping, *, sources=None, placeholders=()):
    """Apply only explicit overrides. Preserve row order, values and untouched source data."""
    if not mapping:
        return rows
    targets = tuple(dict.fromkeys(targets))
    known = set(sources) if sources is not None else {key for row in rows for key in row}
    bound = [s for s in mapping.values() if s]
    reserved = set(bound)
    if (not mapping.keys() <= set(targets) or len(reserved) != len(bound) or not reserved <= known):
        raise HTTPException(400, INVALID_MAPPING)
    automatic = [t for t in targets if t not in mapping and t not in placeholders]
    edited = {_meaning(t) for t in mapping}
    result = []
    previous = None
    for row in rows:
        if row.keys() != previous:
            remaining = [s for s in row if s not in reserved]
            chosen = {**match_headers(automatic, remaining), **mapping}
            for name in placeholders:
                if name not in mapping:
                    chosen.update(match_headers([name], remaining))
            # Keep unrelated labels (e.g. grouping fields) but remove aliases
            # of edited targets so downstream matching cannot undo a skip.
            consumed = set(chosen.values())
            extras = [s for s in remaining if s not in consumed and _meaning(s) not in edited]
            previous = row.keys()
        projected = {s: row[s] for s in extras}
        for target, source in chosen.items():
            if source and source in row:
                projected[target] = row[source]
        result.append(projected)
    return result


def align_rows(rows, headers):
    """Match per row schema so different files may use different source labels."""
    previous_keys = None
    mapping = {}
    for row in rows:
        if not isinstance(row, dict):
            yield {}
            continue
        if row.keys() != previous_keys:
            mapping = match_headers(headers, row)
            previous_keys = row.keys()
        aligned = {}
        for header, source in mapping.items():
            value = row[source]
            if isinstance(value, dict):
                value = value.get("value")
            if not is_blank(value):
                aligned[header] = str(value).strip()
        yield aligned


_MEASURES = {"数量", "单价", "金额", "总金额", "合计", "小计", "数值", "收入", "成本", "利润", "人口",
             "未税金额", "含税金额", "税额", "退款金额", "分期金额"}
_RATES = {"rate", "taxrate", "interestrate", "discountrate", "percentage", "percent", "ratio",
          "税率", "利率", "比例", "折扣率", "百分比", "比率", "占比", "增长率"}
_UNIT = r"[¥￥$€£]|CNY|RMB|USD|EUR"
_NEGATIVE = re.compile(rf"({_UNIT})? *(?:\(([^()]+)\) *({_UNIT})?|-([^()]+))")
_MEASURE_VALUE = re.compile(
    rf"(?P<prefix>{_UNIT})? *"
    r"(?P<number>(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+)(?:\.[0-9]+)?)"
    rf" *(?P<suffix>{_UNIT}|%)?"
)
CURRENCY_MISMATCH = ("The amount currency conflicts with the Excel template. "
                     "Use a matching currency or a plain number format.")


@lru_cache(maxsize=256)
def _measure_name(header):
    meaning = _meaning(header)
    if meaning and len(meaning) > 1 and meaning[-1] == "%":
        return meaning[-2]
    return meaning[-1] if meaning else ""


def formula_value(header, value, number_format, *, currency=""):
    """Recover a numeric formula input only when the actual target style agrees."""
    styles = number_styles(number_format)
    if currency and styles and styles[0].currency and _measure_name(header) in _MEASURES:
        if currency != finance.currency_code(styles[0].currency):
            raise HTTPException(400, CURRENCY_MISMATCH)
    if type(value) in (int, float, Decimal):
        # Direct table writes can bypass the usual conversion to strings.
        number = Decimal(str(value))
        return value if number.is_finite() and len(number.as_tuple().digits) <= 15 else str(value)
    if not isinstance(value, str) or not 0 < len(value) <= 64:
        return value
    if not styles and number_format not in (None, "", "General"):
        return value
    text = value.strip(" ")
    negative = _NEGATIVE.fullmatch(text)
    if negative:
        text = (negative[1] or "") + (negative[2] or negative[4]) + (negative[3] or "")
    match = _MEASURE_VALUE.fullmatch(text)
    if not match or (match["prefix"] and match["suffix"]):
        return value
    unit = match["prefix"] or match["suffix"]
    percent = unit == "%"
    if percent:
        if not styles or not styles[0].percent:
            return value
    elif unit:
        # No conversion or inference across currency symbols or untyped targets.
        if not styles or finance.currency_code(unit) != finance.currency_code(styles[0].currency):
            return value
        if currency and currency != finance.currency_code(unit):
            raise HTTPException(400, CURRENCY_MISMATCH)
    elif (label := _measure_name(header)) not in _MEASURES:
        # A bare ratio already uses Excel's numeric scale. Only text that
        # actually ends in '%' gets divided by 100 below.
        if not styles or not styles[0].percent or label.rstrip("%") not in _RATES:
            return value

    number = match["number"].replace(",", "")
    # A mask can add redundant decimal zeros. Ignore only those padding
    # digits when enforcing Excel's precision limit. Never trim integer zeros.
    compact = number.rstrip("0").rstrip(".") if "." in number else number
    if len(compact.replace(".", "").lstrip("0")) > 15:
        return value
    exact = Decimal(("-" if negative else "") + number + ("e-2" if percent else ""))
    if not percent and "." not in number:
        return int(exact)
    result = float(exact)
    return result if Decimal(str(result)) == exact else value


def restore_measures(rows, headers, *, percent_headers=()):
    """Compatibility helper for callers with only column-level style hints."""
    candidates = {h: "0%" if h in percent_headers else "General" for h in headers
                  if _measure_name(h) in _MEASURES or h in percent_headers}
    for row in rows:
        for header, mask in candidates.items():
            if header in row:
                row[header] = formula_value(header, row[header], mask)
