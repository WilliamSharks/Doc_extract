"""Deterministic, one-to-one matching for spreadsheet and Word templates."""

from collections import defaultdict
import re
import unicodedata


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


def match_headers(targets, sources):
    """Return original keys only for unambiguous pairs, strongest matches first."""
    targets = tuple(dict.fromkeys(t for t in targets if normalize_header(t)))
    sources = tuple(dict.fromkeys(s for s in sources if normalize_header(s)))
    result = {}
    used = set()
    for key in (str, normalize_header, _meaning):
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
        if len(result) == min(len(targets), len(sources)):
            break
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


_MEASURES = {"数量", "单价", "金额", "总金额", "合计", "小计", "数值", "收入", "成本", "利润", "人口"}


def restore_measures(rows, headers):
    """Excel SUM ignores text. Restore plain numbers only in known measure columns."""
    measures = [header for header in headers if (meaning := _meaning(header)) and meaning[-1] in _MEASURES]
    for row in rows:
        for header in measures:
            value = row.get(header)
            if (isinstance(value, str) and len(value) <= 17
                    and re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", value)
                    and len(value.lstrip("-").replace(".", "")) <= 15):
                row[header] = float(value) if "." in value else int(value)
