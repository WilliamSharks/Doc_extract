"""Deterministic filters for extracted rows. Preserve source objects for trace lookup."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from functools import lru_cache
from typing import NamedTuple
import operator
import re
import unicodedata


def _text(value):
    if isinstance(value, dict):
        value = value.get("value")
    return unicodedata.normalize("NFKC", str(value if value is not None else "")).strip()


def _key(value):
    return re.sub(r"[\s_-]", "", _text(value)).casefold()


def user_instructions(requirement):
    # Learned examples, model instructions and illustrative output are never predicates.
    text = re.split(r"={3,}\s*A23|【(?:人工确认标准样本|模板表头|输出模板字段|逐条提取|稳定抽取策略|最高优先级|输出规则)",
                    _text(requirement), maxsplit=1)[0]
    text = re.sub(r"```[\s\S]*?(?:```|$)", "", text)
    return re.sub(r"(?:例如|比如|示例|举例|样例|样本[:：]|\be\.g\.|\bfor example\b|\b(?:example|sample)s?\b)[^。;\n]*",
                  "", text, flags=re.I).strip()


_DAY = re.compile(r"(?<!\d)((?:19|20)\d\d)\s*[-./年]\s*(\d{1,2})\s*[-./月]\s*(\d{1,2})(?!\d)日?")
_STAMP = re.compile(_DAY.pattern + r"(?:(?:[ \t]+|T)(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?(?![\d:]|\.\d))?")
_ZONE = re.compile(r"Z\b|[+-]\d{2}:?\d{2}\b", re.I)
_DATE_NAME = re.compile(r"日期|时间|年月日|(?:^|[ _/.-])(?:date|day|dt|time|datetime|timestamp)$|"
                        r"^(?:invoice|order|due|trade|transaction|start|end|report|payment|delivery)date$", re.I)
_FROM = r"自|从|不早于|起始日期:?|>=|≥|since|from|on or after"
_TO = r"截至|截止(?:到|至)?|不晚于|<=|≤|through|until|on or before|up to|by"
_PERIOD = re.compile(
    r"(?<![a-z0-9])(?:(?P<pre>Q\d)\s+)?(?P<year>(?:19|20)\d\d)(?!\d)"
    r"(?:\s*(?:年\s*|-)?(?:第?(?P<quarter>[一二三四\d])季度|Q(?P<q>\d)(?!\d))"
    r"|\s*(?:年\s*|[-/])(?P<month>\d{1,2})(?!\d)月?(?:份)?"
    r"|\s*年(?:度|全年)?)?", re.I)
_PERIOD_COLUMN = re.compile(r"^(?:统计|报告|会计|所属|交易|结算)?(?:年份|年度|年|年月|月份|季度|期间|周期|统计期|year|month|quarter|period)$", re.I)
_PERIOD_INTENT = re.compile(
    rf"(?:{_FROM}|{_TO}|提取|保留|筛选|仅限|只要|只看|查询|统计|日期|时间|年份|年度|月份|季度|期间|"
    r"\b(?:for|in|on|extract|year|date|quarter|month|between|before|after))\s*(?:为|是|在|:|=)?$", re.I)


def _period_bounds(match):
    year = int(match["year"])
    quarter = (match["pre"] or "")[1:] or match["quarter"] or match["q"]
    if quarter:
        index = int(quarter) if quarter.isdigit() else "一二三四".index(quarter) + 1
        month, length = 3 * index - 2, 3
    elif match["month"]:
        month, length = int(match["month"]), 1
    else:
        month, length = 1, 12
    start = date(year, month, 1)
    following = date(year + 1, 1, 1) if month + length == 13 else date(year, month + length, 1)
    return start, following - timedelta(days=1)


def _schema_date(left, right):
    schema = re.search(r"(?:表头|列名|列标题|字段|格式|命名|\b(?:format|column|header)s?\b)[^,;。\n]*$", left, re.I)
    return ((schema and not _PERIOD_INTENT.search(left))
            or re.search(r"^[^,;。\n]{0,24}(?:列名|字段|格式|表头|标题)", right) or right.startswith("列"))


def _periods(text, names):
    """Ignore period labels in output schemas, examples and display formats."""
    masked = _STAMP.sub(lambda match: " " * len(match[0]), text)
    for match in _PERIOD.finditer(masked):
        left = masked[max(0, match.start() - 48):match.start()].rstrip()
        right = masked[match.end():match.end() + 32].lstrip()
        if match[0] == match["year"] and not re.search(r"(?:年份|年度|\byear|\bin)\s*[:=为]?\s*$", left, re.I):
            continue
        if _schema_date(left, right):
            continue
        # An actual measurement column such as 2025年GDP can be compared or
        # requested alongside a date column. It must not constrain its dates.
        if any(_text(name).startswith(match[0]) and
               (match[0] + right).startswith(_text(name)) for name in names):
            continue
        if (not left or _PERIOD_INTENT.search(left)
                or re.search(r"(?:至|到|[-~—–]|\bto|\band|\bthrough|\buntil|和|或|、)$", left, re.I)
                or re.match(r"(?:的?(?:数据|记录|明细)|期间|起|之前|之后|至|到|[~—–])", right)):
            yield match


def _day(match):
    return date(*map(int, match.groups()[:3]))


def _bounds(match, timed):
    """Represent the precision supplied by the user or the source cell."""
    if not timed:
        return _day(match), _day(match)
    hour, minute, second, fraction = match.groups()[3:]
    if hour and _ZONE.match(match.string, match.end()):
        raise ValueError("Time zone conversion required")
    start = datetime(*map(int, match.groups()[:3]), int(hour or 0), int(minute or 0),
                     int(second or 0), int((fraction or "").ljust(6, "0")))
    if hour is None:
        period = timedelta(days=1)
    elif second is None:
        period = timedelta(minutes=1)
    else:
        period = timedelta(microseconds=10 ** (6 - len(fraction or "")))
    return start, start + period - timedelta(microseconds=1)


def _date_stamps(text):
    return [m for m in _STAMP.finditer(text)
            if not _schema_date(text[max(0, m.start()-48):m.start()].rstrip(), text[m.end():m.end()+32].lstrip())]


class _DateSpec(NamedTuple):
    start: date | None
    end: date | None
    columns: list[str]
    single: bool


def _date_fields(left, names, periods):
    columns = [name for name in names if _DATE_NAME.search(str(name))]
    label = re.sub(rf"(?:{_FROM}|{_TO}|between|after|before|[<>]|早于|晚于)$", "", left, flags=re.I)
    label = _key(label).rstrip(":=为在从自")
    specific = re.search(r"(?:开票|付款|支付|交易|结算|签订|到期|开始|结束|统计|报告|订单|发票|监测|采样|创建|更新)(?:日期|时间)$|"
                         r"(?:invoice|order|due|trade|transaction|start|end|report|payment|delivery)date$", label)
    if periods and not specific:
        period_columns = [name for name in names if _PERIOD_COLUMN.fullmatch(_key(name))]
        columns = [name for name in period_columns if label.endswith(_key(name))] or columns or period_columns
    explicit = [name for name in columns if label.endswith(_key(name))]
    if specific:
        return [name for name in explicit if _key(name).endswith(specific[0])]
    if explicit:
        return [max(explicit, key=lambda c: len(_key(c)))]
    return columns


def _date_spec(text, names, warnings, periods):
    days = _date_stamps(text)
    if days and periods:
        warnings.append("Mixed calendar periods and dates require review")
        return None
    days = periods or days
    if not days:
        return None
    first = days[0]
    left, right = text[:first.start()].rstrip(), text[first.end():].lstrip()
    if len(days) == 1 and re.match(r"(?:至|到|[~—–-]|to\b)\s*\d|第?[一二三四五六七八九十\d]+季度", right, re.I):
        warnings.append("Incomplete date range")
        return None
    try:
        timed = not periods and any(m[4] for m in days)
        step = timedelta(microseconds=1) if timed else timedelta(days=1)
        start, end = _period_bounds(first) if periods else _bounds(first, timed)
        if len(days) > 1:
            link = text[first.end():days[1].start()].strip().lower()
            is_range = len(days) == 2 and (re.fullmatch(r"到|至|[-~—–]|to|through|until", link)
                                           or (link == "and" and left.lower().endswith("between")))
            if is_range:
                _, end = _period_bounds(days[1]) if periods else _bounds(days[1], timed)
                if start > end:
                    raise ValueError
                return _DateSpec(start, end, _date_fields(left, names, periods), False)
            elif not periods and all(_bounds(m, timed) == (start, end) for m in days[1:]):
                # Collapse repeated literal selectors, never opposite bounds or
                # constraints on different columns that happen to use the same day.
                prefixes = [text[max(0, m.start()-80):m.start()].rstrip() for m in days]
                targets = {tuple(_date_fields(prefix, names, False)) for prefix in prefixes}
                boundary = rf"(?:{_FROM}|{_TO}|[<>]|早于|晚于|\bbefore|\bafter)$"
                suffixes = {match[0] if (match := re.match(r"及以前|及之前|及以后|及之后|为止|起|之前|之后",
                                                            text[m.end():m.end()+16].lstrip())) else ""
                            for m in days}
                if len(targets) > 1 or len(suffixes) > 1 or any(re.search(boundary, p, re.I) for p in prefixes):
                    warnings.append("Ambiguous repeated date constraints")
                    return None
            else:
                warnings.append("Ambiguous date selection")
                return None
        if re.search(rf"(?:{_TO})$", left, re.I) or re.match(r"及以前|及之前|为止", right):
            start = None
        elif re.search(rf"(?:{_FROM})$", left, re.I) or re.match(r"及以后|及之后|起", right):
            end = None
        elif re.search(r"(?:早于|<|\bbefore)$", left, re.I) or right.startswith("之前"):
            start, end = None, start - step
        elif re.search(r"(?:晚于|>|\bafter)$", left, re.I) or right.startswith("之后"):
            start, end = end + step, None
        elif not periods and left and not re.search(r"日期|时间|提取|筛选|保留|仅限|只要|当天|\b(?:date|time|timestamp|datetime|on|extract|for)\b", left, re.I):
            return None
    except ValueError:
        warnings.append("Invalid date range")
        return None
    return _DateSpec(start, end, _date_fields(left, names, periods), True)


def _date_test(start, end, columns, normalizer):
    timed = isinstance(start or end, datetime)

    @lru_cache(maxsize=256)
    def matches(raw):
        try:
            period = None if timed else _PERIOD.fullmatch(raw)
            if period:
                earliest, latest = _period_bounds(period)
            else:
                value = _text(normalizer(raw)) if normalizer and not timed else raw
                match = (_STAMP if timed else _DAY).match(value)
                if not match:
                    return None
                earliest, latest = _bounds(match, timed)
        except ValueError:
            return None
        if (start and latest < start) or (end and earliest > end):
            return False
        if (start and earliest < start) or (end and latest > end):
            return None
        return True

    # Combine physical year/month columns before comparing interval bounds.
    # A bare month or quarter on its own does not identify a calendar period.
    years = [c for c in columns if _key(c) in {"年份", "年度", "年", "year"}]
    months = [c for c in columns if _key(c) in {"月份", "month"}]
    quarters = [c for c in columns if _key(c) in {"季度", "quarter"}]
    if len(years) == 1 and (len(months) == 1 or len(quarters) == 1):
        monthly = len(months) == 1
        detail = months[0] if monthly else quarters[0]

        def check_period(row):
            year = _text(row.get(years[0])).rstrip("年度")
            value = _text(row.get(detail))
            if not re.fullmatch(r"(?:19|20)\d\d", year) or len(value) > 16:
                return None
            if not value:
                return matches(year)
            if monthly:
                return matches(year + "年" + value.rstrip("月份") + "月")
            return matches(year + "年" + value.lstrip("第Qq").rstrip("季度") + "季度")

        return check_period

    def check(row):
        status = False
        for name in columns:
            raw = _text(row.get(name))
            if not raw:
                continue
            matched = matches(raw) if len(raw) <= 128 else None
            if matched:
                return True
            if matched is None:
                status = None
        return status
    return check


_PLACES = {
    "cities": {"城市", "城市名", "城市名称", "所在城市", "所属城市", "地级市", "地市", "市", "city", "cityname"},
    "regions": {"地区", "所在地区", "地区名称", "区域", "区域名称", "region", "area"},
    "provinces": {"省", "省份", "省区", "省份名称", "所在省", "所属省", "所在省份", "所属省份", "省级行政区", "province"},
}
_PLACE = re.compile(r"(城市|地区|区域|省份|\bcity|\bregion|\bprovince)\s*(?:是|为|:|=|\bis\b)\s*"
                    r"([^,;。\n]{1,100}?)(?=的|且|并|\s+(?:(?:and\s+)?[a-z]+\s*(?:[<>=]|over|above|below)|gdp)|[,;。\n]|$)", re.I)
_AREA = r"([\u4e00-\u9fff]{2,6}?(?:省|自治区|特别行政区|市))"
_ADMIN_AREA = re.compile(r"(?:仅限|只要|筛选|提取|保留|位于|来自|^(?=[\u4e00-\u9fff]{2,3}省))"
                         r"(?:\s*出)?\s*(?:20\d\d年)?"
                         r"(?!城市|省份|地区|区域|所在|所属|各|全国|全部|所有)" + _AREA)
_NEXT_AREA = re.compile(r"\s*(?:[,、/和与及或]|以及)\s*" + _AREA)
_NEXT_NAMED_PLACE = re.compile(r"\s*,\s*([\u4e00-\u9fff]{2,6}?)(?=的?(?:数据|记录)|[,;。\n]|$)")
_PLACE_SEPARATOR = re.compile(r"[、/]|以及|(?<=[\u4e00-\u9fff]{2})[和与及或](?=[\u4e00-\u9fff]{2})|\b(?:or|and)\b", re.I)
_SOURCE = {"来源文件", "源文件", "原文片段", "来源页码", "sourcefile", "sourcefilename", "sourceexcerpt", "sourcepage"}


def _place_name(value):
    return re.sub(r"(?<=..)省$|(?<=..)市$|特别行政区$|(?:壮族|回族|维吾尔)?自治区$", "", _key(value))


def _places(text, warnings):
    def extend(category, values, pos, explicit):
        while True:
            following = _NEXT_AREA.match(text, pos)
            if following and (category == "regions" or following[1].endswith("市") != (category == "cities")):
                warnings.append("Mixed location levels require review")
                return []
            if not following and explicit:
                following = _NEXT_NAMED_PLACE.match(text, pos)
            if not following:
                return values
            values.append(following[1])
            pos = following.end()

    for match in _PLACE.finditer(text):
        category = next(key for key, synonyms in _PLACES.items() if _key(match[1]) in synonyms)
        value = re.sub(r"(?:数据|记录)$", "", match[2]).strip(" '\"“”")
        if value and _key(value) not in set().union(*_PLACES.values()):
            if _COMPARE.search(value):
                warnings.append("Ambiguous location and numeric condition")
                continue
            places = _PLACE_SEPARATOR.split(re.sub(r"\s*([和与及或])\s*", r"\1", value))
            yield category, extend(category, places, match.end(), True)
    for match in _ADMIN_AREA.finditer(text):
        place = match[1]
        if place.endswith(("城市", "省市", "地市", "所在省", "所属省", "来源省")):
            continue
        category = "cities" if place.endswith("市") else "provinces"
        yield category, extend(category, [place], match.end(), False)


_OPS = {
    ">=": (operator.ge, r">=|≥|不低于|不少于|大于等于|大于或等于|至少|at least|greater than or equal to"),
    "<=": (operator.le, r"<=|≤|不高于|不超过|至多|小于等于|小于或等于|at most|no more than|less than or equal to"),
    ">": (operator.gt, r">|超过|大于|高于|多于|greater than|more than|above|over"),
    "<": (operator.lt, r"<|小于|低于|少于|less than|below|under"),
    "=": (operator.eq, r"==?|等于|equals?"),
}
_NUMBER = r"[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
_UNIT = r"(?:万亿|亿|千万|百万|万|千)(?:元|人|吨|件|个)?|人民币|美元|元|人|吨|件|个|%|CNY|RMB|USD"
_QUANTITY = rf"(?:(?P<symbol>[$¥])\s*)?(?P<number>{_NUMBER})\s*(?P<unit>{_UNIT})?"
_COMPARE = re.compile(r"(?P<op>" + "|".join(pattern for _, pattern in _OPS.values()) + r")\s*" +
                      _QUANTITY + r"(?![\d%]|[,./-]\d|年|月|日)", re.I)
_CELL = re.compile(_QUANTITY, re.I)
_SUFFIX = re.compile(rf"(?:\(\s*({_UNIT})\s*\)|/\s*({_UNIT})|(%))$", re.I)
_GDP = {"gdp", "gdp总量", "地区生产总值", "国内生产总值", "地区生产总值(gdp)"}
_POWERS = {"万亿": 12, "亿": 8, "千万": 7, "百万": 6, "万": 4, "千": 3}


def _field(prefix, names):
    """Bind the immediately preceding label. Equal-strength alternatives are ambiguous."""
    prefix = re.sub(r"\s+is$", "", prefix[-256:].rstrip(), flags=re.I)
    prefix = re.split(r"\b(?:only|where|filter|and|or|rows|with|extract|keep|select|when)\s+", prefix, flags=re.I)[-1]
    prefix = _key(prefix).rstrip("为是的:\"'”】")
    hits = []
    for name in names:
        full = _key(name)
        plain = _SUFFIX.sub("", full)
        for label in ({plain, full} | (_GDP if plain in _GDP else set())):
            if not label or not prefix.endswith(label):
                continue
            head = prefix[:-len(label)]
            if head.endswith(("人均", "非", "不", "排除", "预计", "扣除", "累计", "净")):
                continue
            if label[0].isascii() and head and head[-1].isascii() and head[-1].isalpha():
                continue
            hits.append(((len(label), label == full, label == plain), name))
    if not hits:
        return None
    best = max(score for score, _ in hits)
    choices = {name for score, name in hits if score == best}
    return next(iter(choices)) if len(choices) == 1 else None


def _unit(unit):
    unit = unit.upper()
    if unit in ("人民币", "¥", "CNY", "RMB"):
        return "元", 0
    if unit in ("$", "USD"):
        return "美元", 0
    for prefix, exponent in _POWERS.items():
        if unit.startswith(prefix):
            return unit[len(prefix):], exponent
    return unit, -2 if unit == "%" else 0


def _numeric_test(name, match, symbol, columns):
    suffix = _SUFFIX.search(_key(name))
    header = next(filter(None, suffix.groups())) if suffix else ""
    measure = _SUFFIX.sub("", _key(name))
    unit_fields = [c for c in columns if _key(c) in {measure + "单位", measure + "unit"}]
    if not unit_fields:
        unit_fields = [c for c in columns if _key(c) in {"单位", "计量单位", "unit", "units"}]
    currency_fields = [c for c in columns if _key(c) in {"币种", "货币", "currency", "currencycode"}]
    threshold = Decimal(match["number"].replace(",", ""))
    requested = match["unit"] or match["symbol"] or header
    compare = _OPS[symbol][0]

    def evaluate(raw, row=None):
        if not raw:
            return False
        negative = raw.startswith("(") and raw.endswith(")")
        value = _CELL.fullmatch(raw[1:-1] if negative else raw) if len(raw) <= 128 else None
        if not value:
            return None
        actual = Decimal(value["number"].replace(",", ""))
        # A per-record scale can differ from the threshold (万元 vs 亿元).
        # Only measurement units count here. A 单位 column may name an employer.
        units = {_text(row.get(c)) for c in unit_fields}
        units = {u for u in units if re.fullmatch(_UNIT, u, re.I)}
        if len(units) > 1:
            return None
        row_unit = next(iter(units), "")
        unit = value["unit"] or row_unit or header or value["symbol"] or ""
        if row_unit and header and not value["unit"] and _unit(row_unit) != _unit(header):
            return None
        # An unlabelled fractional rate can be stored as 0.125 for 12.5%.
        fraction = not unit and requested == "%" and actual.copy_abs() < 1
        source, power = _unit(unit or ("" if fraction else requested))
        target, target_power = _unit(requested or unit)
        kinds = {kind for kind in (source, target, _unit(header)[0], _unit(row_unit)[0],
                                   _unit(value["symbol"] or "")[0], _unit(match["symbol"] or "")[0]) if kind}
        if kinds.intersection({"元", "美元"}) or measure in {"金额", "amount", "总金额", "总价", "price"}:
            kinds.update(_unit(c)[0] for key in currency_fields if (c := _text(row.get(key))))
        if len(kinds) > 1:
            return None
        with localcontext() as context:
            context.prec = max(len(raw), len(match["number"])) + 8
            return compare((-actual if negative else actual).scaleb(power), threshold.scaleb(target_power))

    if unit_fields or currency_fields:
        return lambda row: evaluate(_text(row.get(name)), row)
    # Cache a repeated amount only when all unit and currency evidence is
    # fixed by the column itself. Never reuse results across requests.
    cached = lru_cache(maxsize=512)(evaluate)

    def check(row):
        raw = _text(row.get(name))
        return cached(raw) if len(raw) <= 128 else None

    return check


_KEYWORD = re.compile(r"(不包含|不含|排除|包含|关键[词字]|\b(?:exclude|excluding|include|including|contains?|containing|keyword)\b)"
                      r"\s*(?:关键[词字])?\s*[:=]?\s*([^,。;\n]{1,80}?)"
                      r"(?=的?(?:数据|记录|行)|且|并|排除|\s+(?:and|rows?|records?)\b|[,。;\n]|$)", re.I)
_KEEP = re.compile(r"(?:只|仅)(?:保留|提取|填入)\s*([^,;。\n]{1,20}?)的?(?:数据|记录)")
_STATUS = re.compile(r"(?:状态|结论|结果|是否合格|status|result|verdict)$", re.I)
_STATUS_EQUAL = re.compile(r"(状态|结论|结果|\bstatus|\bresult|\bverdict)\s*(?:等于|为|是|:|=|\bis\b)\s*"
                           r"([^,。;\n]{1,30}?)(?=的?(?:数据|记录|行)|且|并|\s+(?:and|rows?|records?)\b|[,。;\n]|$)", re.I)
_STATUS_VALUE = re.compile(r"合格|不合格|达标|不达标|未达标|已?通过|未通过|不通过|未?完成|已完成|待复核|已?取消|"
                           r"[已未待](?:支付|付款|审批|审核|结算|发货|退款|收款)|paid|unpaid|approved|rejected|pass|fail", re.I)


def _keywords(text, names, rows, warnings):
    labels = {_SUFFIX.sub("", _key(name)) for name in names} | {_key(name) for name in names}
    status = [name for name in names if _STATUS.search(_key(name))]
    for match in _STATUS_EQUAL.finditer(text):
        column = _field(text[:match.end(1)], names)
        value = match[2].strip(" '\"“”‘’")
        if (match[1] == "结果" and text[:match.start()].endswith(("输出", "导出", "显示"))
                or value.lower() in {"json", "excel", "csv", "表格"}):
            continue
        if not column or not value or re.search(r"或|和|、|\bor\b", value, re.I):
            warnings.append("Ambiguous status condition")
        else:
            yield column, [value], False, True
    for match in _KEYWORD.finditer(text):
        prefix = text[:match.start()].rstrip()
        if prefix.endswith(("字段", "表头", "列名", "输出", "需要", "应该", "必须", "结果")):
            continue
        terms = [term.strip(" '\"“”‘’") for term in re.split(r"、|或|\bor\b", match[2], flags=re.I)]
        if (any(not term or _key(term) in labels for term in terms)
                or re.search(r"字段|列名|表头|全部|所有|\b(?:all|every|columns?|fields?|headers?)\b", match[2], re.I)
                or _COMPARE.search(match[2]) or _DAY.search(match[2])):
            continue
        negative = match[1].casefold() in ("排除", "不包含", "不含", "exclude", "excluding")
        name = _field(prefix, names)
        if not name and re.search(r"(?:备注|摘要|名称|说明|状态|\b(?:notes?|name|comment|status|description))$",
                                  prefix, re.I):
            warnings.append("No unambiguous column for keyword")
            continue
        exact = match[1] == "排除" and all(_STATUS_VALUE.fullmatch(term) for term in terms)
        if exact and not name and status:
            if len(status) != 1:
                warnings.append("No unambiguous status field")
                continue
            name = status[0]
        yield name, terms, negative, exact
    # A shorthand selection is equality, unlike an explicit "contains".
    # Never accept 不合格 or a comment mentioning 合格 for 只保留合格记录.
    for term in _KEEP.findall(text):
        term = term.strip(" '\"“”‘’")
        if (not term or _key(term) in labels or _KEYWORD.search(term) or _COMPARE.search(term)
                or _STATUS_EQUAL.search(term) or term.endswith(("省", "市", "区"))
                or re.search(r"年|月|日|字段|列|、", term)):
            continue
        if _STATUS_VALUE.fullmatch(term):
            if len(status) == 1:
                yield status[0], [term], False, True
            else:
                warnings.append("No unambiguous status field")
        elif any(_text(row.get(name)) == term for row in rows for name in names):
            yield None, [term], False, True


def _unsupported_logic(text):
    # A chain of AND predicates would invert exclusions or silently shrink a union.
    if re.search(r"(?:不要|无需|不必|不需要)(?:按|筛选|过滤|排除|提取)|\b(?:do not|don't|without)\s+filter", text, re.I):
        return True
    for clause in re.split(r"[,;。\n]", text):
        negative = re.search(r"排除|不包含|\bexclud(?:e|ing)\b", clause, re.I)
        if negative:
            tail = clause[negative.end():]
            if (_PLACE.search(tail) or _COMPARE.search(tail) or _DAY.search(tail)
                    or _STATUS_EQUAL.search(tail) or re.search(r"(?:19|20)\d\d(?:年|Q\d|[-/]\d+)", tail, re.I)):
                return True
    if re.search(r"(?:状态|结论|结果)\s*(?:不等于|不是|不为|!=)", text):
        return True
    # OR within a single location list is safe even with a following threshold.
    text = re.sub(r"(?<=[省市区])\s*或\s*(?=[\u4e00-\u9fff]{2,6}?(?:省|市|自治区|特别行政区))", "、", text)
    text = _PLACE.sub(lambda m: m[0] if re.search(r"[:=<>]|状态|结论|\d", m[2])
                      else re.sub(r"或|\bor\b", "、", m[0], flags=re.I), text)
    disjunction = re.search(r"或(?!等于)|\bor\b(?!\s+(?:equal|before|after)\b)", text, re.I)
    if disjunction:
        tail = text[disjunction.end():]
        if (_COMPARE.search(tail) or _DAY.search(tail) or _PLACE.search(tail) or _KEYWORD.search(tail)
                or _STATUS_EQUAL.search(tail) or re.search(r"合格或|或不合格|或合格", text)):
            return True
    return False


_SECTION = re.compile(
    r"(?:第\s*[一二三四五六七八九十\d]+\s*张?表|(?:表格?|组|\btable|\bgroup)\s*[一二三四五六七八九十\d]+)"
    r"[ \t]*(?:[:、.]|(?=\r?\n))", re.I)


class _CityDates(NamedTuple):
    city_field: str
    cities: list[str]
    spec: _DateSpec


def _city_date_groups(text, names):
    """Only pair dates with cities inside explicit tables or self-contained clauses."""
    if not _PLACE.search(text) or not _STAMP.search(text):
        return text, []
    parts = _SECTION.split(text)
    if len(parts) >= 3:
        common, blocks = parts[0], parts[1:]
        if not any(_STAMP.search(block) for block in blocks):
            return text, []  # A shared time preceding all the tables.
    else:
        clauses = [(c, bool(_STAMP.search(c)), bool(_PLACE.search(c))) for c in re.split(r"[;。\n]+", text)]
        blocks = [c for c, stamp, place in clauses if stamp and place]
        labels = [(c, stamp) for c, stamp, place in clauses if stamp != place]
        stamp_count = sum(stamp for _, stamp in labels)
        if not blocks and stamp_count >= 2 and len(labels) - stamp_count >= 2:
            # Repeated alternating labels are unambiguous. Do not zip arbitrary
            # lists of cities and times solely because their lengths match.
            if len(labels) % 2 or any(a[1] == b[1] for a, b in zip(labels, labels[1:])):
                raise ValueError("Unpaired city and time labels")
            blocks = [a[0] + "\n" + b[0] for a, b in zip(labels[::2], labels[1::2])]
        elif len(blocks) < 2:
            return text, []
        elif labels:
            raise ValueError("Unassigned city or timestamp")
        common = "\n".join(c for c, stamp, place in clauses if not stamp and not place)
    if _date_stamps(common) or _PLACE.search(common) or any(_periods(common, names)):
        raise ValueError("Unassigned city or timestamp")
    city_fields = [name for name in names if _key(name) in _PLACES["cities"]]
    if len(city_fields) != 1:
        raise ValueError("No unique city column")

    groups = []
    for block in blocks:
        local_warnings = []
        spec = _date_spec(block, names, local_warnings, list(_periods(block, names)))
        remaining = _STAMP.sub(" ", block)
        # Keep either label order, including two labels on the same line.
        remaining = re.sub(r"\s+(?=(?:[\u4e00-\u9fff]{0,5}(?:时间|日期)|date|time)\s*[:=])", ",", remaining, flags=re.I)
        locations = list(_places(remaining, local_warnings))
        if (not spec or len(spec.columns) != 1 or local_warnings or len(locations) != 1
                or locations[0][0] != "cities" or not locations[0][1]
                or _unsupported_logic(block) or _COMPARE.search(remaining)
                or _KEYWORD.search(remaining) or _STATUS_EQUAL.search(remaining)):
            raise ValueError("Incomplete or ambiguous city and time group")
        cities = list(dict.fromkeys(place.strip() for place in locations[0][1] if place.strip()))
        if not cities or any(re.search(r"[:=<>]", city) for city in cities):
            raise ValueError("Ambiguous city label")
        groups.append(_CityDates(city_fields[0], cities, spec))
    return common, groups


def _group_test(groups, normalizer, filters):
    """Index predicates by city, keeping row multiplicity and original order."""
    by_city, predicates = {}, {}
    assignments = filters["city_date_groups"] = []
    city_field = groups[0].city_field
    for _, cities, (start, end, columns, single) in groups:
        key = (columns[0], start, end)
        if key not in predicates:
            predicates[key] = _date_test(start, end, columns, normalizer)
        for city in cities:
            by_city.setdefault(_place_name(city), {})[key] = predicates[key]
        assignments.append({"cities": cities, "column": columns[0],
                            "start": start.isoformat() if start else "", "end": end.isoformat() if end else ""})
        if single and isinstance(start, datetime) and end:
            filters["exact_datetimes"].append(start.isoformat(sep=" "))
    filters["cities"] = list(dict.fromkeys(city for group in groups for city in group.cities))
    filters["exact_datetimes"] = list(dict.fromkeys(filters["exact_datetimes"]))
    normalize = lru_cache(maxsize=256)(_place_name)

    def check(row):
        raw = _text(row.get(city_field))
        if not raw or len(raw) > 128:
            return None
        status = False
        for (column, _, _), test in by_city.get(normalize(raw), {}).items():
            decision = test(row) if _text(row.get(column)) else None
            if decision:
                return True
            if decision is None:
                status = None
        return status

    return check


def apply_filters(rows, requirement, columns=None, *, date_normalizer=None):
    """Return matching original row objects in input order and JSON-safe diagnostics."""
    data = rows if isinstance(rows, list) else list(rows or ())
    text = user_instructions(requirement)
    names = list(dict.fromkeys(columns or (key for row in data for key in row)))
    names = [key for key in names if _key(key) and _key(key) not in _SOURCE]
    warnings = []
    filters = dict(date_range=None, exact_datetimes=[], cities=[], regions=[], provinces=[],
                   include_keywords=[], exclude_keywords=[], numeric=[])
    diag = dict(applied=False, before_count=len(data), input_row_count=len(data),
                date_columns=[], start="", end="", filters=filters, warnings=warnings, date_filtered=False)
    if _unsupported_logic(text):
        warnings.append("Review complex or negated conditions manually")
        text = ""

    def apply(kind, fields, check):
        nonlocal data
        if not fields:
            warnings.append(f"No unambiguous column for {kind}")
            return
        if not data:
            return
        known = False
        kept = []
        uncertain = 0
        single = len(fields) == 1
        for row in data:
            present = fields[0] in row if single else any(name in row for name in fields)
            decision = check(row) if present else None
            if decision is None:
                uncertain += 1
            elif not known and any(_text(row.get(name)) for name in fields):
                known = True
            if decision is not False:
                kept.append(row)
        if not known:
            warnings.append(f"No comparable values for {kind}")
            return
        if uncertain:
            warnings.append(f"{kind}: {uncertain} unrecognized values kept for review")
        data = kept
        diag["applied"] = diag[kind + "_filtered"] = True

    try:
        text, groups = _city_date_groups(text, names)
    except ValueError as exc:
        warnings.append(str(exc))
        text, groups = "", []
    periods = list(_periods(text, names))
    spec = _date_spec(text, names, warnings, periods)
    if not spec and warnings and _PLACE.search(text):
        text, periods = "", []  # Do not apply one half of an ambiguous city/time condition.
    if groups:
        fields = list(dict.fromkeys(group.spec.columns[0] for group in groups))
        diag["date_columns"] = fields
        apply("date", [groups[0].city_field, *fields], _group_test(groups, date_normalizer, filters))
        diag["city_filtered"] = diag["date_filtered"]
        # Distinct points do not form a continuous time range.
        if all(group.spec == groups[0].spec for group in groups):
            spec = groups[0].spec
    if spec:
        start, end, fields, single = spec
        timed = isinstance(start or end, datetime)
        fmt = "%Y/%m/%d %H:%M:%S.%f" if timed else "%Y/%m/%d"
        diag.update(start=start.strftime(fmt) if start else "",
                    end=end.strftime(fmt) if end else "", date_columns=fields)
        if timed and start and end and single:
            filters["exact_datetimes"] = [start.isoformat(sep=" ")]
        filters["date_range"] = {"start": start.isoformat() if start else "", "end": end.isoformat() if end else ""}
        if not groups:
            apply("date", fields, _date_test(start, end, fields, date_normalizer))
    if periods:
        # Keep adjacent constraints visible, e.g. 只保留2025年2月合格的记录.
        parts = []
        offset = 0
        for period in periods:
            parts.append(text[offset:period.start()])
            offset = period.end()
        text = " ".join([*parts, text[offset:]])
    text = _STAMP.sub(" ", text)
    for category, places in _places(text, warnings):
        places = [place.strip() for place in places if place.strip()]
        filters[category].extend(places)
    for category, labels in _PLACES.items():
        if not filters[category] or (groups and category == "cities"):
            continue
        fields = [key for key in names if _key(key) in labels]
        accepted = {_place_name(place) for place in filters[category]}
        if not fields and category in ("cities", "provinces"):
            # A generic region column may instead be a sales territory. Only use
            # it when the requested place occurs verbatim in that column.
            fields = [key for key in names if _key(key) in _PLACES["regions"]
                      and any(_place_name(row.get(key)) in accepted for row in data)]
        normalized = lru_cache(maxsize=256)(_place_name)

        def place_matches(row):
            for key in fields:
                value = _text(row.get(key))
                if len(value) <= 128 and normalized(value) in accepted:
                    return True
            return False

        apply({"cities": "city", "regions": "region", "provinces": "province"}[category], fields, place_matches)
    for name, terms, negative, exact in _keywords(text, names, data, warnings):
        fields = [name] if name else names
        filters["exclude_keywords" if negative else "include_keywords"].extend(terms)
        wanted = {term.casefold() for term in terms}

        def matches(row):
            for key in fields:
                value = _text(row.get(key)).casefold()
                hit = value in wanted if exact else any(term in value for term in wanted)
                if hit:
                    return not negative
            return negative
        apply("keyword", fields, matches)
    previous = previous_name = None
    for match in _COMPARE.finditer(text):
        name = _field(text[max(0, match.start()-256):match.start()], names)
        if previous and re.fullmatch(r"\s*(?:且|并且|and)\s*", text[previous.end():match.start()], re.I):
            name = previous_name
        previous, previous_name = match, name
        if not name or len(match["number"]) > 128:
            warnings.append("No unambiguous numeric comparison")
            continue
        symbol = next(code for code, (_, pattern) in _OPS.items() if re.fullmatch(pattern, match["op"], re.I))
        filters["numeric"].append({"column": name, "operator": symbol, "value": match["number"],
                                   "unit": match["unit"] or match["symbol"] or ""})
        apply("numeric", [name], _numeric_test(name, match, symbol, names))
    diag["after_count"] = diag["output_row_count"] = len(data)
    if not diag["applied"]:
        diag["reason"] = warnings[0] if warnings else "no supported condition detected"
    return data, diag
