"""Conservative native extraction for already tabular, scalar data."""

import csv
from io import StringIO
import json
from pathlib import Path
import re
import unicodedata

from backend import requirement_filters as filters
from backend.file_storage import ensure_parse_active, max_upload_bytes
from backend.parser import DocumentReadError, read_text_file
from backend.template_hints import is_fill_only
from backend.template_matching import match_headers


MAX_BYTES = 20 * 1024 * 1024
MAX_ROWS = 100_000
MAX_COLUMNS = 256
MAX_CELLS = 500_000
MAX_FIELD_CHARS = 128 * 1024
_LIMIT = "The structured file exceeds the reading limit. Split it into smaller tables and retry."
_UNSAFE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
_COMMAND = re.compile(r"^(?:请\s*)?(?:(?:仅|只)?(?:提取|抽取|筛选|保留|输出|读取|获取)|"
                      r"(?:please\s+)?(?:extract|read|select|keep|return|show|list|filter)\b(?:\s+only\b)?)\s*", re.I)
_ALL = re.compile(r"(?:全部|所有|每条|每行|完整|全部原始)?(?:的)?(?:数据|记录|明细|行|字段|列|信息|表格|内容)?"
                  r"|(?:all|each|every)(?:\s+(?:the\s+)?(?:data|fields?|rows?|records?|columns?|details?))?"
                  r"|rows?|records?|data|按模板(?:字段)?提取|按表头提取|逐行提取", re.I)
_DEFAULT = {"请根据用户要求从目标文件中提取信息并输出 json", "请智能提取文档中的核心实体要素"}
_TEMPLATE_REQUEST = re.compile(
    r"(?:请|麻烦)?(?:帮我)?(?:按(?:照)?|根据)(?:模板(?:字段)?|表头)(?:提取|抽取)(?:所有|全部)?(?:数据|记录|明细)?"
    r"|(?:please\s+)?(?:fill(?:\s+in)?|populate)\s+(?:the\s+)?(?:template|form)")
_ROW_SUFFIX = re.compile(r"[,;。]?\s*(?:每(?:条|笔|个)?(?:记录|明细)?一行|一条一行|逐行提取|"
                         r"one row per record|one record per row)$", re.I)
_HEADER = re.compile(r"(?:编号|序号|姓名|名称|日期|时间|金额|数量|价格|备注|城市|省份|地区|项目|部门|电话|地址|状态|结论)$"
                     r"|\b(?:id|code|name|date|time|amount|quantity|price|city|province|region|email|phone|"
                     r"address|department|notes?|description|status|value|gdp)\b", re.I)


class StructuredRow(dict):
    """Keep physical provenance outside the schema and serialized row."""
    __slots__ = ("source_index", "line_index", "source_text", "source_header", "has_data")

    def __init__(self, values, source_index, source_text, line_index=None):
        super().__init__(values)
        self.source_index = source_index
        self.line_index = line_index
        self.source_text = source_text
        self.source_header = None
        # A requested column may be empty in an otherwise legitimate record.
        self.has_data = any(v is not None and (not isinstance(v, str) or v.strip()) for v in self.values())


def _norm(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _filter_only(request, body, columns):
    """Require a complete, supported predicate. One recognized clause is insufficient."""
    _, diag = filters.apply_filters([], request, columns)
    if diag["warnings"]:
        return False
    spec = diag["filters"]
    body = re.sub(r"的?(?:所有|全部)?(?:明细|数据|记录|城市|行)$", "", body).strip()
    if spec["date_range"]:
        if len(diag["date_columns"]) != 1:
            return False
        dates = list(filters._STAMP.finditer(body)) or list(filters._PERIOD.finditer(body))
        if not dates:
            return False
        before = body[:dates[0].start()].strip()
        after = body[dates[-1].end():].strip()
        before = re.sub(rf"(?:{filters._FROM}|{filters._TO}|between|before|after|早于|晚于|>|<)$",
                        "", before, flags=re.I).rstrip(" :=为")
        return (before in ("", "日期", "时间", "date", _norm(diag["date_columns"][0]))
                and after in ("", "起", "之前", "之后", "及以前", "及以后"))

    if spec["include_keywords"] or spec["exclude_keywords"]:
        terms = spec["include_keywords"] + spec["exclude_keywords"]
        if len(terms) != 1 or not filters._STATUS_VALUE.fullmatch(terms[0]):
            return False
        status = [_norm(c) for c in columns if filters._STATUS.search(c)]
        if body in (terms[0], "排除" + terms[0]):
            return len(status) == 1
        return any(re.fullmatch(re.escape(c) + r"\s*(?:为|是|等于|:|=|is)\s*" + re.escape(terms[0]), body)
                   for c in status)

    # Literal provinces/cities can precede a numeric threshold. Reject any
    # residual text such as rankings, aggregation, calculations or exclusions.
    areas = [spec[k] for k in ("cities", "provinces", "regions") if spec[k]]
    if areas:
        if len(areas) != 1 or len(areas[0]) > 8:
            return False
        names = [_norm(value) for value in areas[0]]
        if any(not re.fullmatch(r"[\u3400-\u9fff]{2,8}|[a-z][a-z -]{1,30}", value) for value in names):
            return False
        separator = r"\s*(?:[,、/和与及或]|以及|or|and)\s*"
        location = re.match(r"(?:(?:省份|地区|区域|城市|province|city|region)\s*(?:为|是|:|=|is)\s*)?"
                            + separator.join(map(re.escape, names)), body)
        if not location:
            return False
        body = re.sub(r"^\s*(?:,|且|并且|and\b)?\s*", "", body[location.end():])
    if not spec["numeric"]:
        return bool(areas) and not body
    comparison = filters._COMPARE.search(body)
    if not comparison or len(spec["numeric"]) != 1 or comparison.end() != len(body):
        return False
    label = re.sub(r"\s+is$", "", body[:comparison.start()].strip())
    column = _norm(spec["numeric"][0]["column"])
    plain = filters._SUFFIX.sub("", column)
    return label in {column, plain} or (plain in filters._GDP and label in filters._GDP)


def local_columns(requirement, headers, columns, *, allow_template_fill=True) -> list[str] | None:
    """Return source columns in requested order, or None if a model must interpret the task."""
    columns = list(columns)
    if not columns or len(columns) > MAX_COLUMNS or len(headers or ()) > MAX_COLUMNS:
        return None
    if any(not isinstance(c, str) or not c.strip() or len(c) > 256 for c in columns):
        return None
    names = {_norm(c): c for c in columns}
    if len(names) != len(columns):
        return None
    if getattr(requirement, "original", requirement) != requirement:
        return None
    request = _norm(str(requirement or "")).rstrip("。.!！ ")
    if len(request) > 1024:
        return None
    targets = match_headers(headers, columns) if headers else {}
    if headers and len(targets) != len(headers):
        return None
    if allow_template_fill and targets and request not in names:
        # Only a complete, one-to-one template mapping qualifies. Keep the
        # source columns and their order for the normal mapping and trace steps.
        task = _ROW_SUFFIX.sub("", request).strip()
        if is_fill_only(task) or _TEMPLATE_REQUEST.fullmatch(task):
            return columns
    body = _ROW_SUFFIX.sub("", _COMMAND.sub("", request)).strip()
    if request in _DEFAULT or (_ALL.fullmatch(body) and body not in names):
        return columns
    if _COMMAND.match(request):
        fields = re.sub(r"^(?:字段|列名|以下字段|columns?|fields?)\s*:\s*", "", body)
        labels = [s.strip() for s in re.split(r"[,、]|和|以及|与|\band\b", fields)]
        if labels and all(label in names for label in labels):
            selected = [names[label] for label in labels]
            if len(set(selected)) == len(selected) and set(targets.values()).issubset(selected):
                return selected
            return None
    return columns if _filter_only(request, body, columns) else None


def can_extract_locally(requirement, headers, columns) -> bool:
    return local_columns(requirement, headers, columns) is not None


def _check_size(rows, width):
    if rows > MAX_ROWS or width > MAX_COLUMNS or rows * width > MAX_CELLS:
        raise DocumentReadError(_LIMIT)


def _csv_rows(text):
    # Bound even a single row containing millions of separators before the
    # csv reader materializes it. Quoted separators and newlines are data.
    quoted = False
    width = 1
    for index, mark in enumerate(re.finditer(r'["\r\n,]', text), 1):
        if index % 262144 == 0:
            ensure_parse_active()
        if mark[0] == '"':
            if not quoted and mark.start() and text[mark.start()-1] not in ',\r\n"':
                return None
            quoted = not quoted
        elif not quoted:
            width = 1 if mark[0] in "\r\n" else width + 1
            if width > MAX_COLUMNS:
                raise DocumentReadError(_LIMIT)

    stream = StringIO(text, newline="")
    reader = csv.reader(stream, strict=True)
    columns = [c.strip() for c in next(reader, [])]
    if len(columns) < 2 or any(not any(ch.isalpha() for ch in c) or c.startswith(("=", "+", "-", "@"))
                               or "\n" in c or "\r" in c for c in columns):
        return None
    if len(set(map(_norm, columns))) != len(columns):
        return None
    rows = []
    end_line, end = reader.line_num, stream.tell()
    header = text[:end].rstrip("\r\n")
    for values in reader:
        start_line, end_line = end_line, reader.line_num
        start, end = end, stream.tell()
        if not values:
            continue
        if len(values) != len(columns):
            return None
        _check_size(len(rows) + 1, len(columns))
        if any(len(v) > MAX_FIELD_CHARS for v in values):
            raise DocumentReadError(_LIMIT)
        rows.append(StructuredRow(zip(columns, values), len(rows), text[start:end].rstrip("\r\n"), start_line))
        if len(rows) % 1024 == 0:
            ensure_parse_active()
    # CSV repeats key strings in the saved JSON, even for empty cells.
    if sum(len(c.encode("utf-8")) for c in columns) * len(rows) > MAX_BYTES:
        raise DocumentReadError(_LIMIT)
    if rows:
        rows[0].source_header = header
    return rows or None


def _object(pairs):
    obj = {key.strip(): value for key, value in pairs}
    if len(obj) != len(pairs) or "" in obj:
        raise ValueError("Ambiguous keys")
    return obj


def _invalid_number(value):
    raise ValueError("Not a JSON number")


def _json_rows(text):
    # Flat records require at most three levels, counting an optional wrapper.
    # Bound punctuation outside strings before allocating Python containers.
    depth = containers = commas = 0
    objects, spans = [], []
    quoted = False
    for index, mark in enumerate(re.finditer(r'\\.|["{}\[\],:]', text), 1):
        if index % 262144 == 0:
            ensure_parse_active()
        if mark[0] == '"':
            quoted = not quoted
        elif not quoted:
            if mark[0] in ("{", "["):
                depth += 1
                containers += 1
                if mark[0] == "{":
                    objects.append([mark.start(), 0])
                if depth > 3:
                    return None
            elif mark[0] in ("}", "]"):
                if mark[0] == "}":
                    if not objects:
                        return None
                    start, _ = objects.pop()
                    if depth > 1:
                        spans.append((start, mark.end()))
                depth -= 1
            elif mark[0] == ",":
                commas += 1
            elif mark[0] == ":" and objects:
                objects[-1][1] += 1
                if objects[-1][1] > MAX_COLUMNS:
                    raise DocumentReadError(_LIMIT)
            if containers > MAX_ROWS + 2 or commas > MAX_CELLS:
                raise DocumentReadError(_LIMIT)
    # Preserve the original decimal/exponent token rather than converting to
    # binary floating point. Large IDs must also survive JavaScript and Excel.
    rows = json.loads(text, object_pairs_hook=_object, parse_float=str, parse_constant=_invalid_number,
                      parse_int=lambda s: int(s) if len(s.lstrip("-")) <= 15 and s != "-0" else s)
    if isinstance(rows, dict) and len(rows) == 1:
        key = next(iter(rows))
        if key in {"data", "rows", "records", "items", "result"}:
            rows = rows[key]
    if not isinstance(rows, list) or not rows or len(rows) != len(spans) or not isinstance(rows[0], dict):
        return None
    keys = rows[0].keys()
    _check_size(len(rows), len(keys))
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.keys() != keys:
            return None
        for value in row.values():
            if isinstance(value, (list, dict)) or isinstance(value, str) and _UNSAFE.search(value):
                return None
            if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
                raise DocumentReadError(_LIMIT)
        start, end = spans[index]
        rows[index] = StructuredRow(row, index, text[start:end])
    return rows


def read_structured(path, requirement, headers) -> list[StructuredRow] | None:
    """Return complete source records, leaving final filtering to the shared pipeline."""
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in (".csv", ".json"):
        return None
    try:
        if path.stat().st_size > min(MAX_BYTES, max_upload_bytes()):
            raise DocumentReadError(_LIMIT)
    except OSError as exc:
        raise DocumentReadError("Could not read the source file. Check the file and upload it again.") from exc
    ensure_parse_active()
    text = read_text_file(path, preserve_newlines=True)
    if _UNSAFE.search(text):
        return None
    try:
        rows = _csv_rows(text) if ext == ".csv" else _json_rows(text)
    except csv.Error as exc:
        if "field larger" in str(exc):
            raise DocumentReadError(_LIMIT) from None
        return None
    except (ValueError, RecursionError):
        return None
    if not rows:
        return None
    columns = list(rows[0])
    if any(_UNSAFE.search(c) for c in columns):
        return None
    selected = local_columns(requirement, headers, columns)
    if selected is None:
        return None
    if ext == ".csv" and not headers and selected == columns and not any(_HEADER.search(c) for c in columns):
        # An all-text first record can be a row of values rather than a header.
        # Without recognizable labels, require a clear change to numeric data
        # or an explicit request naming every column.
        requested = _COMMAND.match(_norm(str(requirement or "")))
        explicit = requested and all(_norm(c) in requested.string[requested.end():] for c in columns)
        numeric = any(not re.search(r"\d", c) and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", rows[0][c].strip())
                      for c in columns)
        if not explicit and not numeric:
            return None
    if selected == columns:
        return rows
    # Projection changes only the data, never the original source snapshot.
    for row in rows:
        values = {key: row[key] for key in selected}
        row.clear()
        row.update(values)
    return rows
