"""
generic_regex_rule_library_enhanced.py

增强版通用本地正则规则库
改进点：
1. 更稳的数值/金额/百分比/区间归一
2. 更少的噪音命中（重叠消解、泛匹配收紧）
3. 更强的日期时间覆盖（中文日期、月日、年月日时分秒、时间段）
4. 更实用的候选排序（字段附近抓值时按距离/规则优先级排序）
"""

from __future__ import annotations

import decimal
import re
from functools import lru_cache
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Pattern, Tuple


# ============================================================
# 基础工具
# ============================================================

CJK_RE = r"\u4e00-\u9fff"


def clean_text(text: str) -> str:
    text = str(text or "")
    text = text.replace("\u3000", " ")
    text = text.replace("\r", "\n")
    text = text.replace("（", "(").replace("）", ")")
    text = text.replace("【", "[").replace("】", "]")
    text = text.replace("，", ",").replace("；", ";").replace("：", ":")
    text = text.replace("—", "-").replace("–", "-")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def strip_noise_prefix(text: str) -> str:
    s = normalize_space(text)
    s = re.sub(r"^(约|大约|约为|约合|约计|预计|估计|近|接近|大概|超过|超|不足|不到|至少|至多|约莫)\s*", "", s)
    return s.strip()


def normalize_numeric_unit_spacing(text: str) -> str:
    s = normalize_space(text)
    s = re.sub(r"(?<=\d)\s+(?=[A-Za-z\u4e00-\u9fff%℃°])", "", s)
    s = re.sub(r"(?<=[A-Za-z\u4e00-\u9fff%℃°])\s+(?=\d)", "", s)
    return s.strip()


def normalize_punctuation(text: str) -> str:
    s = str(text or "")
    s = s.replace("％", "%")
    s = s.replace("／", "/")
    s = s.replace("：", ":")
    s = s.replace("，", ",")
    return s


def normalize_common_value(text: str) -> str:
    s = normalize_punctuation(text)
    s = normalize_space(s)
    s = strip_noise_prefix(s)
    s = normalize_numeric_unit_spacing(s)
    return s


def remove_thousand_separators(text: str) -> str:
    return re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", str(text or ""))


def normalize_decimal_str(num_text: str) -> str:
    raw = remove_thousand_separators(num_text).strip()
    if not raw:
        return raw
    try:
        d = decimal.Decimal(raw)
    except Exception:
        return raw
    normalized = format(d.normalize(), "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".") or "0"
    return normalized


def normalize_numeric_token(text: str) -> str:
    text = normalize_common_value(text)
    m = re.fullmatch(r"([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(.*)", text)
    if not m:
        return text
    num, suffix = m.groups()
    return f"{normalize_decimal_str(num)}{suffix.strip()}"


def contains_cjk(text: str) -> bool:
    return bool(re.search(rf"[{CJK_RE}]", str(text or "")))


@dataclass
class MatchResult:
    rule_name: str
    category: str
    text: str
    normalized: str
    start: int
    end: int
    groups: Dict[str, str] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RegexRule:
    name: str
    category: str
    pattern: Pattern[str]
    normalizer: Optional[Callable[[re.Match[str]], str]] = None
    priority: int = 100

    def extract(self, text: str) -> List[MatchResult]:
        results: List[MatchResult] = []
        for m in self.pattern.finditer(text):
            raw = m.group(0)
            normalized = self.normalizer(m) if self.normalizer else normalize_common_value(raw)
            groups = {k: v for k, v in m.groupdict().items() if v is not None}
            results.append(
                MatchResult(
                    rule_name=self.name,
                    category=self.category,
                    text=raw,
                    normalized=normalized,
                    start=m.start(),
                    end=m.end(),
                    groups=groups,
                )
            )
        return results


CJK_UNIT = r"(?:万亿|千亿|百亿|十亿|亿|千万|百万|十万|万|千|百)?"
NUMBER = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
RANGE_SEP = r"(?:~|〜|～|-|—|–|至|到)"
DATE_SEP = r"(?:-|/|\.|年)"
TIME_SEP = r":"
CN_NUMBER = r"(?:零|一|二|三|四|五|六|七|八|九|十|百|千|万|亿|两)+"
MONEY_UNIT = r"(?:元|万元|亿元|美元|美金|欧元|英镑|日元|韩元|人民币)"
QUANTITY_UNIT = r"(?:人|例|份|家|户|个|项|起|次|台|吨|公斤|千克|克|米|公里|㎡|m2|km2|件|笔|页|所|名|支|箱|辆|亩|小时|分钟|秒|天|周|月|年|%|℃|度)"
GENERIC_UNIT = rf"(?:{MONEY_UNIT}|{QUANTITY_UNIT})?"
ENTITY_SUFFIX = r"(?:省|市|县|区|州|盟|旗|乡|镇|村|街道|社区|公司|集团|大学|学院|医院|研究院|中心|委员会|办公室|部门|银行|政府|协会|学校|工厂|项目部|实验室)?"



def norm_passthrough(m: re.Match[str]) -> str:
    return normalize_common_value(m.group(0))


def norm_number(m: re.Match[str]) -> str:
    return normalize_numeric_token(m.group(0))


def norm_percent(m: re.Match[str]) -> str:
    raw = normalize_common_value(m.group(0)).lower()
    raw = raw.replace("percent", "%")
    raw = re.sub(r"\s+", "", raw)
    m2 = re.match(rf"(?P<num>{NUMBER})%$", raw)
    if not m2:
        return raw
    return f"{normalize_decimal_str(m2.group('num'))}%"


def norm_money(m: re.Match[str]) -> str:
    raw = normalize_common_value(m.group(0))
    raw = raw.replace("美金", "美元")
    raw = raw.replace("RMB", "人民币").replace("rmb", "人民币")

    # 兼容符号前缀金额：￥1,200 / ¥3.5万 / $12.8 / €800
    symbol_map = {"￥": "元", "¥": "元", "$": "美元", "€": "欧元", "£": "英镑"}
    m_symbol = re.match(rf"(?P<symbol>[￥¥$€£])\s*(?P<num>{NUMBER})\s*(?P<cjk>{CJK_UNIT})?", raw)
    if m_symbol:
        unit = symbol_map.get(m_symbol.group("symbol"), "")
        cjk = m_symbol.group("cjk") or ""
        return f"{normalize_decimal_str(m_symbol.group('num'))}{cjk}{unit}"

    raw = raw.replace("￥", "元").replace("¥", "元")
    mo = re.match(rf"(?P<num>{NUMBER})\s*(?P<cjk>{CJK_UNIT})\s*(?P<unit>{MONEY_UNIT})", raw)
    if not mo:
        return normalize_numeric_token(raw)
    return f"{normalize_decimal_str(mo.group('num'))}{mo.group('cjk')}{mo.group('unit')}"


def norm_quantity(m: re.Match[str]) -> str:
    raw = normalize_common_value(m.group(0))
    mo = re.match(rf"(?P<num>{NUMBER})\s*(?P<cjk>{CJK_UNIT})\s*(?P<unit>{QUANTITY_UNIT})", raw)
    if not mo:
        return normalize_numeric_token(raw)
    return f"{normalize_decimal_str(mo.group('num'))}{mo.group('cjk')}{mo.group('unit')}"


def norm_phone(m: re.Match[str]) -> str:
    raw = normalize_space(m.group(0))
    raw = re.sub(r"(?i)\s*(?:转|分机|ext\.?|x)\s*", "x", raw)
    raw = re.sub(r"[^\d+xX]", "", raw)
    raw = re.sub(r"(?i)x+", "x", raw)
    return raw


def norm_email(m: re.Match[str]) -> str:
    return m.group(0).strip().lower()


def norm_url(m: re.Match[str]) -> str:
    return m.group(0).strip().rstrip(".,;)]}。；，、")


def norm_id_like(m: re.Match[str]) -> str:
    return normalize_space(m.group(0)).upper()


def norm_date(m: re.Match[str]) -> str:
    g = m.groupdict()
    year = g.get("year", "")
    month = g.get("month", "")
    day = g.get("day", "")
    if year and month and day:
        return f"{year.zfill(4)}-{month.zfill(2)}-{day.zfill(2)}"
    if year and month:
        return f"{year.zfill(4)}-{month.zfill(2)}"
    if month and day:
        return f"{month.zfill(2)}-{day.zfill(2)}"
    return normalize_common_value(m.group(0))


def norm_time(m: re.Match[str]) -> str:
    g = m.groupdict()
    hour = g.get("hour", "")
    minute = g.get("minute", "00")
    second = g.get("second", "")
    if second:
        return f"{hour.zfill(2)}:{minute.zfill(2)}:{second.zfill(2)}"
    return f"{hour.zfill(2)}:{minute.zfill(2)}"


def norm_datetime(m: re.Match[str]) -> str:
    g = m.groupdict()
    date = f"{g['year'].zfill(4)}-{g['month'].zfill(2)}-{g['day'].zfill(2)}"
    hour = g["hour"].zfill(2)
    minute = g["minute"].zfill(2)
    second = g.get("second")
    if second:
        return f"{date} {hour}:{minute}:{second.zfill(2)}"
    return f"{date} {hour}:{minute}"


def norm_range(m: re.Match[str]) -> str:
    g = m.groupdict()
    left = normalize_decimal_str(g.get("left", ""))
    right = normalize_decimal_str(g.get("right", ""))
    unit = normalize_common_value(g.get("unit", ""))
    if unit:
        return f"{left}~{right}{unit}"
    return f"{left}~{right}"


def _first_group(g: Dict[str, str], *names: str) -> str:
    for name in names:
        val = g.get(name)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def _normalize_date_parts(year: str = "", month: str = "", day: str = "") -> str:
    if year and month and day:
        return f"{year.zfill(4)}-{month.zfill(2)}-{day.zfill(2)}"
    if year and month:
        return f"{year.zfill(4)}-{month.zfill(2)}"
    if year:
        return year.zfill(4)
    if month and day:
        return f"{month.zfill(2)}-{day.zfill(2)}"
    return ""


def norm_date_range(m: re.Match[str]) -> str:
    g = m.groupdict()
    left = _normalize_date_parts(
        _first_group(g, "year1", "l_year"),
        _first_group(g, "month1", "l_month"),
        _first_group(g, "day1", "l_day"),
    )
    right_year = _first_group(g, "year2", "r_year") or _first_group(g, "year1", "l_year")
    right = _normalize_date_parts(
        right_year,
        _first_group(g, "month2", "r_month"),
        _first_group(g, "day2", "r_day"),
    )
    return f"{left}~{right}" if left and right else normalize_common_value(m.group(0))


def norm_year_range(m: re.Match[str]) -> str:
    g = m.groupdict()
    left = _first_group(g, "left")
    right = _first_group(g, "right")
    return f"{left}~{right}" if left and right else normalize_common_value(m.group(0))


def norm_quarter(m: re.Match[str]) -> str:
    raw = normalize_common_value(m.group(0)).upper()
    g = m.groupdict()
    year = _first_group(g, "year", "year2")
    q = _first_group(g, "quarter", "quarter2")
    cn_map = {"一": "1", "二": "2", "三": "3", "四": "4"}
    q = cn_map.get(q, q)
    if not year or not q:
        m2 = re.search(r"(20\d{2}).*?(?:Q([1-4])|第?([一二三四1234])季度)", raw, flags=re.I)
        if m2:
            year = m2.group(1)
            q = m2.group(2) or cn_map.get(m2.group(3), m2.group(3))
    return f"{year}-Q{q}" if year and q else raw


def norm_half_year(m: re.Match[str]) -> str:
    g = m.groupdict()
    year = _first_group(g, "year")
    half = _first_group(g, "half")
    half_norm = "H1" if half in {"上", "前", "1", "一"} else "H2"
    return f"{year}-{half_norm}" if year else normalize_common_value(m.group(0))


def norm_week(m: re.Match[str]) -> str:
    g = m.groupdict()
    year = _first_group(g, "year")
    week = _first_group(g, "week")
    if year and week:
        return f"{year}-W{week.zfill(2)}"
    return normalize_common_value(m.group(0))


def norm_ratio(m: re.Match[str]) -> str:
    raw = normalize_common_value(m.group(0))
    raw = raw.replace("比", ":")
    raw = re.sub(r"\s*[:：]\s*", ":", raw)
    return raw


def norm_chinese_amount(m: re.Match[str]) -> str:
    return normalize_numeric_unit_spacing(strip_noise_prefix(normalize_punctuation(m.group(0))))


def norm_bank_card(m: re.Match[str]) -> str:
    return re.sub(r"\D", "", m.group(0))


def norm_postal_code(m: re.Match[str]) -> str:
    return re.sub(r"\D", "", m.group(0))[-6:]


def norm_license_plate(m: re.Match[str]) -> str:
    return re.sub(r"\s+", "", normalize_punctuation(m.group(0))).upper()


def norm_ip(m: re.Match[str]) -> str:
    return m.group(0).strip().lower().rstrip(".,;，。；")


def norm_mac(m: re.Match[str]) -> str:
    raw = re.sub(r"[^0-9A-Fa-f]", "", m.group(0)).upper()
    return ":".join(raw[i:i + 2] for i in range(0, len(raw), 2)) if len(raw) == 12 else m.group(0).upper()


def norm_coordinate(m: re.Match[str]) -> str:
    raw = normalize_common_value(m.group(0))
    raw = raw.replace("北纬", "lat=").replace("纬度", "lat=").replace("东经", "lng=").replace("经度", "lng=")
    raw = re.sub(r"\s+", "", raw)
    return raw


def norm_contact_id(m: re.Match[str]) -> str:
    return normalize_space(m.group(0)).strip("：: ")


def norm_case_no(m: re.Match[str]) -> str:
    raw = normalize_space(m.group(0))
    raw = raw.replace("(", "（").replace(")", "）")
    return raw


def norm_anchor_value(m: re.Match[str]) -> str:
    g = m.groupdict()
    for name in ("value", "name", "code"):
        val = g.get(name)
        if val:
            return normalize_common_value(val)
    return normalize_common_value(m.group(0))



def build_default_rules() -> List[RegexRule]:
    rules: List[RegexRule] = []

    rules.extend([
        RegexRule(
            name="datetime_ymd_hms",
            category="datetime",
            pattern=re.compile(
                rf"(?P<year>\d{{4}}){DATE_SEP}(?P<month>\d{{1,2}}){DATE_SEP}(?P<day>\d{{1,2}})(?:日)?"
                rf"\s*(?:T|\s)\s*(?P<hour>\d{{1,2}}){TIME_SEP}(?P<minute>\d{{1,2}})(?:{TIME_SEP}(?P<second>\d{{1,2}}))?"
            ),
            normalizer=norm_datetime,
            priority=10,
        ),
        RegexRule(
            name="datetime_ymd_hms_cn",
            category="datetime",
            pattern=re.compile(
                r"(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})日"
                r"\s*(?P<hour>\d{1,2})时(?P<minute>\d{1,2})分?(?:钟)?(?:\s*(?P<second>\d{1,2})秒)?"
            ),
            normalizer=norm_datetime,
            priority=12,
        ),
        RegexRule(
            name="date_ymd_cn_or_sep",
            category="date",
            pattern=re.compile(
                r"(?:(?P<year>\d{4})年(?P<month>\d{1,2})月(?P<day>\d{1,2})日)|(?:(?P<year2>\d{4})[-/.](?P<month2>\d{1,2})[-/.](?P<day2>\d{1,2}))"
            ),
            normalizer=lambda m: norm_date(type('M', (), {'groupdict': lambda self: {'year': m.group('year') or m.group('year2') or '', 'month': m.group('month') or m.group('month2') or '', 'day': m.group('day') or m.group('day2') or ''}})()),
            priority=20,
        ),
        RegexRule(
            name="date_ym",
            category="date",
            pattern=re.compile(r"(?<![\dA-Za-z])(?:(?P<year>\d{4})年(?P<month>\d{1,2})月|(?P<year2>\d{4})[-/.](?P<month2>\d{1,2})(?![-/.]\d))(?![\dA-Za-z])"),
            normalizer=lambda m: norm_date(type('M', (), {'groupdict': lambda self: {'year': m.group('year') or m.group('year2') or '', 'month': m.group('month') or m.group('month2') or '', 'day': ''}})()),
            priority=30,
        ),
        RegexRule(
            name="date_md_cn",
            category="date",
            pattern=re.compile(r"(?<!\d)(?P<month>\d{1,2})月(?P<day>\d{1,2})日(?!\d)"),
            normalizer=norm_date,
            priority=35,
        ),
        RegexRule(
            name="date_range_ymd_full",
            category="date_range",
            pattern=re.compile(
                r"(?P<year1>20\d{2})(?:年|-|/|\.)(?P<month1>\d{1,2})(?:月|-|/|\.)(?P<day1>\d{1,2})(?:日)?"
                r"\s*(?:~|〜|～|-|—|–|至|到|--)\s*"
                r"(?P<year2>20\d{2})(?:年|-|/|\.)(?P<month2>\d{1,2})(?:月|-|/|\.)(?P<day2>\d{1,2})(?:日)?"
            ),
            normalizer=norm_date_range,
            priority=18,
        ),
        RegexRule(
            name="date_range_ymd_same_year",
            category="date_range",
            pattern=re.compile(
                r"(?P<year1>20\d{2})年(?P<month1>\d{1,2})月(?P<day1>\d{1,2})日?"
                r"\s*(?:~|〜|～|-|—|–|至|到)\s*"
                r"(?P<month2>\d{1,2})月(?P<day2>\d{1,2})日?"
            ),
            normalizer=norm_date_range,
            priority=19,
        ),
        RegexRule(
            name="year_range",
            category="year_range",
            pattern=re.compile(r"(?P<left>20\d{2})\s*(?:年)?\s*(?:~|〜|～|-|—|–|至|到)\s*(?P<right>20\d{2})\s*年"),
            normalizer=norm_year_range,
            priority=26,
        ),
        RegexRule(
            name="quarter_cn_or_q",
            category="quarter",
            pattern=re.compile(r"(?:(?P<year>20\d{2})年(?:第)?(?P<quarter>[一二三四1234])季度)|(?:(?P<year2>20\d{2})\s*Q(?P<quarter2>[1-4]))", flags=re.I),
            normalizer=norm_quarter,
            priority=27,
        ),
        RegexRule(
            name="half_year_cn",
            category="half_year",
            pattern=re.compile(r"(?P<year>20\d{2})年(?P<half>上|下|前|后|1|2|一|二)半年"),
            normalizer=norm_half_year,
            priority=28,
        ),
        RegexRule(
            name="week_cn",
            category="week",
            pattern=re.compile(r"(?P<year>20\d{2})年(?:第)?(?P<week>\d{1,2})周"),
            normalizer=norm_week,
            priority=29,
        ),
        RegexRule(
            name="time_hm",
            category="time",
            pattern=re.compile(rf"(?<!\d)(?P<hour>\d{{1,2}}){TIME_SEP}(?P<minute>\d{{2}})(?:{TIME_SEP}(?P<second>\d{{2}}))?(?!\d)"),
            normalizer=norm_time,
            priority=40,
        ),
        RegexRule(
            name="time_hm_cn",
            category="time",
            pattern=re.compile(r"(?<!\d)(?P<hour>\d{1,2})时(?P<minute>\d{1,2})分?(?:钟)?(?:\s*(?P<second>\d{1,2})秒)?(?!\d)"),
            normalizer=norm_time,
            priority=41,
        ),
        RegexRule(
            name="time_range",
            category="time_range",
            pattern=re.compile(
                r"(?<![\dA-Za-z-])(?P<left>\d{1,2}:\d{2}(?::\d{2})?)\s*(?:~|〜|～|-|—|–|至|到)\s*(?P<right>\d{1,2}:\d{2}(?::\d{2})?)(?![\dA-Za-z-])"
            ),
            normalizer=norm_range,
            priority=45,
        ),
    ])

    rules.extend([
        RegexRule(
            name="percentage",
            category="percentage",
            pattern=re.compile(rf"{NUMBER}\s*(?:%|％|percent\b)", flags=re.I),
            normalizer=norm_percent,
            priority=50,
        ),
        RegexRule(
            name="basis_point",
            category="percentage",
            pattern=re.compile(rf"{NUMBER}\s*(?:BP|bps|个基点|基点)", flags=re.I),
            normalizer=norm_passthrough,
            priority=52,
        ),
        RegexRule(
            name="ratio_colon_or_cn",
            category="ratio",
            pattern=re.compile(rf"(?<![\dA-Za-z])(?:{NUMBER})\s*(?:[:：]|比)\s*(?:{NUMBER})(?![\dA-Za-z])"),
            normalizer=norm_ratio,
            priority=55,
        ),
        RegexRule(
            name="numeric_range_with_unit",
            category="range",
            pattern=re.compile(
                rf"(?P<left>{NUMBER})\s*{RANGE_SEP}\s*(?P<right>{NUMBER})\s*(?P<unit>(?:{MONEY_UNIT}|{QUANTITY_UNIT}|{CJK_UNIT}(?:{MONEY_UNIT}|{QUANTITY_UNIT})))"
            ),
            normalizer=norm_range,
            priority=60,
        ),

    ])

    rules.extend([
        RegexRule(
            name="money_amount_symbol_prefix",
            category="money",
            pattern=re.compile(rf"(?:¥|￥|\$|€|£)\s*{NUMBER}\s*{CJK_UNIT}?"),
            normalizer=norm_money,
            priority=68,
        ),
        RegexRule(
            name="money_amount",
            category="money",
            pattern=re.compile(rf"{NUMBER}\s*{CJK_UNIT}\s*{MONEY_UNIT}"),
            normalizer=norm_money,
            priority=70,
        ),
        RegexRule(
            name="money_amount_cn_number",
            category="money",
            pattern=re.compile(rf"{CN_NUMBER}\s*(?:{CJK_UNIT})?\s*{MONEY_UNIT}"),
            normalizer=norm_chinese_amount,
            priority=72,
        ),
        RegexRule(
            name="quantity_amount",
            category="quantity",
            pattern=re.compile(rf"{NUMBER}\s*{CJK_UNIT}\s*{QUANTITY_UNIT}"),
            normalizer=norm_quantity,
            priority=80,
        ),
        RegexRule(
            name="quantity_amount_cn_number",
            category="quantity",
            pattern=re.compile(rf"{CN_NUMBER}\s*(?:{CJK_UNIT})?\s*{QUANTITY_UNIT}"),
            normalizer=norm_chinese_amount,
            priority=82,
        ),
        RegexRule(
            name="number_with_generic_unit",
            category="measurement",
            pattern=re.compile(rf"{NUMBER}\s*{CJK_UNIT}\s*(?:人|例|份|家|户|个|项|起|次|台|吨|公斤|千克|克|米|公里|㎡|m2|km2|件|笔|页|所|名|支|箱|辆|亩|小时|分钟|秒|天|周|月|年|%|℃|度)"),
            normalizer=norm_quantity,
            priority=90,
        ),
        RegexRule(
            name="plain_number",
            category="number",
            pattern=re.compile(rf"(?<![\w./-]){NUMBER}(?![\w./-])"),
            normalizer=norm_number,
            priority=200,
        ),
    ])

    rules.extend([
        RegexRule(
            name="mobile_phone_cn",
            category="phone",
            pattern=re.compile(r"(?:\+?86[- ]?)?(?:1[3-9]\d)[- ]?\d{4}[- ]?\d{4}(?:\s*(?:转|ext\.?|x)\s*\d{1,6})?", flags=re.I),
            normalizer=norm_phone,
            priority=100,
        ),
        RegexRule(
            name="landline_cn",
            category="phone",
            pattern=re.compile(r"(?:\+?86[- ]?)?(?:0\d{2,3}[- ]?)\d{7,8}(?:[- ]?\d{1,6})?"),
            normalizer=norm_phone,
            priority=110,
        ),
        RegexRule(
            name="email",
            category="email",
            pattern=re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
            normalizer=norm_email,
            priority=120,
        ),
        RegexRule(
            name="url",
            category="url",
            pattern=re.compile(r"(?:https?://|www\.)[^\s<>\]\)]+", flags=re.I),
            normalizer=norm_url,
            priority=130,
        ),
        RegexRule(
            name="qq_number",
            category="contact_id",
            pattern=re.compile(r"(?:QQ|qq|企鹅号)\s*[:：]?\s*[1-9][0-9]{4,12}"),
            normalizer=norm_contact_id,
            priority=132,
        ),
        RegexRule(
            name="wechat_id",
            category="contact_id",
            pattern=re.compile(r"(?:微信|微信号|WeChat|wechat)\s*[:：]?\s*[A-Za-z][-_A-Za-z0-9]{5,19}", flags=re.I),
            normalizer=norm_contact_id,
            priority=134,
        ),
    ])

    rules.extend([
        RegexRule(
            name="id_card_cn",
            category="id_like",
            pattern=re.compile(r"\b\d{17}[\dXx]\b"),
            normalizer=norm_id_like,
            priority=140,
        ),
        RegexRule(
            name="bank_card_like",
            category="bank_card",
            pattern=re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)"),
            normalizer=norm_bank_card,
            priority=142,
        ),
        RegexRule(
            name="postal_code_cn",
            category="postal_code",
            pattern=re.compile(r"(?:邮编|邮政编码)\s*[:：]?\s*(?<!\d)\d{6}(?!\d)"),
            normalizer=norm_postal_code,
            priority=144,
        ),
        RegexRule(
            name="license_plate_cn",
            category="license_plate",
            pattern=re.compile(r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼使领][A-Z][A-Z0-9]{4,6}[A-Z0-9挂学警港澳]?", flags=re.I),
            normalizer=norm_license_plate,
            priority=146,
        ),
        RegexRule(
            name="unified_social_credit_code_cn",
            category="id_like",
            pattern=re.compile(r"\b[0-9A-Z]{18}\b"),
            normalizer=norm_id_like,
            priority=150,
        ),
        RegexRule(
            name="invoice_or_order_like",
            category="id_like",
            pattern=re.compile(r"\b[A-Z]{1,8}[-_ ]?\d{4,24}\b", flags=re.I),
            normalizer=norm_id_like,
            priority=160,
        ),
        RegexRule(
            name="mixed_code_like",
            category="id_like",
            pattern=re.compile(r"\b(?=[A-Za-z0-9-]{6,40}\b)(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9-]+\b"),
            normalizer=norm_id_like,
            priority=300,
        ),
        RegexRule(
            name="ipv4_address",
            category="ip_address",
            pattern=re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"),
            normalizer=norm_ip,
            priority=170,
        ),
        RegexRule(
            name="mac_address",
            category="mac_address",
            pattern=re.compile(r"\b[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}\b|\b[0-9A-Fa-f]{2}(?:-[0-9A-Fa-f]{2}){5}\b"),
            normalizer=norm_mac,
            priority=172,
        ),
        RegexRule(
            name="coordinate_lat_lng_cn",
            category="coordinate",
            pattern=re.compile(r"(?:北纬|纬度)\s*[:：]?\s*-?\d{1,3}(?:\.\d+)?°?\s*[,，;； ]+\s*(?:东经|经度)\s*[:：]?\s*-?\d{1,3}(?:\.\d+)?°?"),
            normalizer=norm_coordinate,
            priority=174,
        ),
        RegexRule(
            name="legal_case_no_cn",
            category="case_no",
            pattern=re.compile(r"[（(]20\d{2}[）)]\s*[\u4e00-\u9fffA-Za-z0-9]{1,12}字?第?\d{1,12}号"),
            normalizer=norm_case_no,
            priority=176,
        ),
    ])

    rules.extend([
        RegexRule(
            name="address_like_cn",
            category="address_like",
            pattern=re.compile(rf"[{CJK_RE}0-9A-Za-z]{{2,40}}(?:路|街|巷|弄|大道|村|社区|园区|大厦|广场|中心)[{CJK_RE}0-9A-Za-z-]{{0,50}}(?:号|室|楼|栋|幢|座|单元|层)"),
            normalizer=norm_passthrough,
            priority=360,
        ),
        RegexRule(
            name="project_name_like",
            category="project_like",
            pattern=re.compile(rf"(?<![{CJK_RE}])[{CJK_RE}A-Za-z0-9]{{2,40}}(?:项目|工程|计划|专项|课题|系统|平台|应用|小程序)(?![{CJK_RE}])"),
            normalizer=norm_passthrough,
            priority=370,
        ),
        RegexRule(
            name="entity_like_cjk_suffix",
            category="entity_like",
            pattern=re.compile(rf"(?<![{CJK_RE}])[{CJK_RE}]{{2,16}}(?:省|市|县|区|州|盟|旗|乡|镇|村|街道|社区|公司|集团|大学|学院|医院|研究院|中心|委员会|办公室|部门|银行|政府|协会|学校|工厂|项目部|实验室)(?![{CJK_RE}])"),
            normalizer=norm_passthrough,
            priority=400,
        ),
        RegexRule(
            name="person_name_cn_like",
            category="person_like",
            pattern=re.compile(rf"(?:姓名|联系人|负责人|法定代表人|经办人|申请人|被申请人|作者|教师|老师|学生|客户|甲方代表|乙方代表)\s*[:：]?\s*(?P<value>[{CJK_RE}]{{2,4}})(?![{CJK_RE}])"),
            normalizer=norm_anchor_value,
            priority=500,
        ),
    ])

    return sorted(rules, key=lambda r: r.priority)



NOISY_ENTITY_WORDS = {
    "有限公司", "有限责任公司", "股份有限公司", "统计公报", "预算执行", "预算收入", "预算支出",
    "国民经济", "社会发展", "一般公共", "公共预算", "高质量发展", "现代化", "新变化",
    "开发说明", "技术要求", "参考信息", "项目说明", "问题说明", "用户期望", "任务要求",
    "数据类型", "稳定运行", "准确识别", "自动化", "智能化",
}


def _is_too_generic_entity(text: str) -> bool:
    t = normalize_space(text)
    if not t:
        return True
    if t in NOISY_ENTITY_WORDS:
        return True
    if len(t) <= 1:
        return True
    if re.fullmatch(rf"[{CJK_RE}]{{2,3}}", t) and t.endswith(("发展", "变化", "情况", "工作", "数据", "报告")):
        return True
    return False


def _match_score(item: MatchResult) -> Tuple[int, int, int, int]:
    span_len = item.end - item.start
    normalized_len = len(item.normalized or "")
    return (
        1000 - item.start,
        -item.priority if hasattr(item, 'priority') else 0,
        span_len,
        normalized_len,
    )


def _overlap_ratio(a: MatchResult, b: MatchResult) -> float:
    left = max(a.start, b.start)
    right = min(a.end, b.end)
    if right <= left:
        return 0.0
    inter = right - left
    shorter = min(a.end - a.start, b.end - b.start)
    return inter / max(shorter, 1)


def _attach_priority(match: MatchResult, priority: int) -> MatchResult:
    match.meta["priority"] = priority
    return match


def post_process_matches(matches: List[MatchResult]) -> List[MatchResult]:
    filtered: List[MatchResult] = []
    for item in matches:
        if not item.normalized:
            continue
        if item.category in {"entity_like", "person_like"} and _is_too_generic_entity(item.normalized):
            continue
        filtered.append(item)

    # 去除同类同规范值重复命中
    seen_exact = set()
    unique: List[MatchResult] = []
    for item in sorted(filtered, key=lambda x: (x.start, -(x.end - x.start), x.meta.get("priority", 9999))):
        key = (item.category, item.normalized, item.start, item.end)
        if key in seen_exact:
            continue
        seen_exact.add(key)
        unique.append(item)

    # 重叠消解：优先保留更具体、优先级更高的规则
    resolved: List[MatchResult] = []
    for item in unique:
        replaced = False
        for i, kept in enumerate(resolved):
            if _overlap_ratio(item, kept) < 0.85:
                continue
            kept_priority = kept.meta.get("priority", 9999)
            item_priority = item.meta.get("priority", 9999)
            choose_item = False
            if item.category != kept.category:
                # 更具体的类型优先于 plain number / person_like / entity_like
                rank = {
                    "datetime": 10, "date_range": 15, "date": 20, "year_range": 22,
                    "quarter": 24, "half_year": 25, "week": 26,
                    "time": 30, "time_range": 35, "range": 40,
                    "percentage": 45, "money": 50, "quantity": 60, "measurement": 70, "ratio": 85,
                    "phone": 90, "email": 100, "url": 110, "contact_id": 112,
                    "bank_card": 115, "postal_code": 118, "id_like": 130, "license_plate": 135,
                    "ip_address": 140, "mac_address": 142, "coordinate": 150, "case_no": 155,
                    "number": 300, "address_like": 350, "project_like": 360,
                    "entity_like": 400, "person_like": 500,
                }
                choose_item = rank.get(item.category, 999) < rank.get(kept.category, 999)
            else:
                choose_item = (item_priority < kept_priority) or (
                    item_priority == kept_priority and (item.end - item.start) > (kept.end - kept.start)
                )
            if choose_item:
                resolved[i] = item
            replaced = True
            break
        if not replaced:
            resolved.append(item)

    return sorted(resolved, key=lambda x: (x.start, x.end, x.meta.get("priority", 9999)))

@lru_cache(maxsize=1)
def _cached_default_rules() -> Tuple[RegexRule, ...]:
    """Compile the default regex rules once per process.

    RegexRule instances are treated as immutable templates; each library gets its
    own list container so ``add_rule`` remains instance-local and backwards compatible.
    """
    return tuple(build_default_rules())


class GenericRegexRuleLibrary:
    def __init__(self, rules: Optional[List[RegexRule]] = None) -> None:
        self.rules = list(rules) if rules is not None else list(_cached_default_rules())

    def add_rule(self, rule: RegexRule) -> None:
        self.rules.append(rule)
        self.rules.sort(key=lambda r: r.priority)

    def extract_all(self, text: str) -> List[MatchResult]:
        cleaned = clean_text(text)
        all_results: List[MatchResult] = []
        for rule in self.rules:
            for match in rule.extract(cleaned):
                match.meta["priority"] = rule.priority
                all_results.append(match)
        return post_process_matches(all_results)

    def extract_by_category(self, text: str) -> Dict[str, List[MatchResult]]:
        grouped: Dict[str, List[MatchResult]] = {}
        for result in self.extract_all(text):
            grouped.setdefault(result.category, []).append(result)
        return grouped

    @staticmethod
    def unique_values_from_matches(matches: Iterable[MatchResult]) -> Dict[str, List[str]]:
        """Group already-extracted matches without rescanning the source text."""
        output: Dict[str, List[str]] = {}
        seen_by_category: Dict[str, set[str]] = {}
        for item in matches:
            if not item.normalized:
                continue
            seen = seen_by_category.setdefault(item.category, set())
            if item.normalized in seen:
                continue
            seen.add(item.normalized)
            output.setdefault(item.category, []).append(item.normalized)
        return output

    def extract_unique_values(self, text: str) -> Dict[str, List[str]]:
        return self.unique_values_from_matches(self.extract_all(text))

    def extract_candidates(self, text: str) -> Dict[str, Any]:
        # One regex pass is enough for both the detailed matches and category summary.
        matches = self.extract_all(text)
        categories = self.unique_values_from_matches(matches)
        return {
            "categories": categories,
            "matches": [
                {
                    "rule_name": m.rule_name,
                    "category": m.category,
                    "text": m.text,
                    "normalized": m.normalized,
                    "start": m.start,
                    "end": m.end,
                    "groups": m.groups,
                    "meta": m.meta,
                }
                for m in matches
            ],
        }



def _candidate_sort_key(value: str, occurrences: List[Tuple[int, int, int]]) -> Tuple[int, int, int, int]:
    min_distance = min((d for d, _, _ in occurrences), default=10**9)
    best_priority = min((p for _, p, _ in occurrences), default=9999)
    freq = len(occurrences)
    total_span = sum(span for _, _, span in occurrences)
    return (min_distance, best_priority, -freq, -total_span)



def find_nearby_value_candidates(
    text: str,
    anchor_keywords: Iterable[str],
    window: int = 60,
    library: Optional[GenericRegexRuleLibrary] = None,
    category_allowlist: Optional[Iterable[str]] = None,
    precomputed_matches: Optional[Iterable[MatchResult]] = None,
) -> Dict[str, List[str]]:
    """
    通用近邻候选抽取。

    默认路径保持原有“对锚点窗口单独抽取”的边界语义。调用方若明确提供
    ``precomputed_matches``，则可以复用整段文本的扫描结果以换取更低计算量。
    """
    lib = library or GenericRegexRuleLibrary()
    cleaned = clean_text(text)
    allowed = set(category_allowlist or [])
    use_allowlist = bool(allowed)
    output: Dict[str, List[str]] = {}
    global_hits = list(precomputed_matches) if precomputed_matches is not None else None

    for anchor in anchor_keywords:
        anchor = str(anchor or "").strip()
        if not anchor:
            continue

        buckets: Dict[str, List[Tuple[int, int, int]]] = {}
        for m in re.finditer(re.escape(anchor), cleaned, flags=re.I):
            anchor_center = (m.start() + m.end()) // 2
            start = max(0, m.start() - window)
            end = min(len(cleaned), m.end() + window)
            if global_hits is None:
                hits = lib.extract_all(cleaned[start:end])
                hit_iter = ((hit, start + hit.start, start + hit.end) for hit in hits)
            else:
                hit_iter = (
                    (hit, hit.start, hit.end)
                    for hit in global_hits
                    if hit.start >= start and hit.end <= end
                )

            for hit, abs_start, abs_end in hit_iter:
                if use_allowlist and hit.category not in allowed:
                    continue
                distance = min(abs(abs_start - anchor_center), abs(abs_end - anchor_center))
                buckets.setdefault(hit.normalized, []).append(
                    (distance, hit.meta.get("priority", 9999), hit.end - hit.start)
                )

        ordered = sorted(buckets.items(), key=lambda kv: _candidate_sort_key(kv[0], kv[1]))
        output[anchor] = [value for value, _ in ordered]

    return output



def build_rule_hint_summary(text: str, library: Optional[GenericRegexRuleLibrary] = None) -> Dict[str, Any]:
    lib = library or GenericRegexRuleLibrary()
    categories = lib.extract_unique_values(text)
    summary = {
        "present_categories": [k for k, v in categories.items() if v],
        "top_values": {k: v[:10] for k, v in categories.items() if v},
        "counts": {k: len(v) for k, v in categories.items() if v},
    }
    return summary


if __name__ == "__main__":
    sample = """
    2020年7月27日 14:35，广东省常住人口约1.26亿，人均GDP约9.60万元，
    当日核酸检测量约38.20万份，新增4例境外输入无症状感染者。
    联系方式：138-0013-8000 转 23，邮箱 test@example.com，网址 https://example.com。
    金额约 7.8 万元，预算收入 1,205.30 亿元，时间段 09:00-11:30，编号 AB-20240727-0099
    """

    lib = GenericRegexRuleLibrary()
    result = lib.extract_candidates(sample)

    import json
    print(json.dumps(result, ensure_ascii=False, indent=2))
