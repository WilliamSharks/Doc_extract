"""Conservative scalar extraction for unit-bearing columns and daily case counts."""

from datetime import date
from functools import lru_cache
import re
from typing import NamedTuple
import unicodedata

from backend.template_matching import is_blank, match_headers, normalize_header


_MEASURE = re.compile(r"(.{2,80}?)[（(](亿元|万元|元|亿|万|万人|人|户|吨|件|个|%|千克|公斤|公里|平方米|美元|万元人民币)[）)]")
_ANNOTATED = re.compile(
    r"([+-]?(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)?)\s*([^\d(（\s]*)\s*"
    r"[（(]\s*(修正值|修订值|核定值|调整后|更正值|最终值)\s*[)）]"
)


@lru_cache(maxsize=512)
def measure(header):
    m = _MEASURE.fullmatch("".join(header.split()))
    return m.groups() if m else None


def separate_measure_notes(result, requirement):
    """Keep revision labels out of scalar fields and index them in final row order."""
    if result.get("mode") != "rows" or re.search(r"原文|原样|保留.*(?:注释|说明|备注|标记)", requirement or ""):
        return
    notes = []
    for header, key in result.get("template_header_map", {}).items():
        spec = measure(header)
        if not spec:
            continue
        for i, row in enumerate(result["rows"]):
            value = row.get(key)
            if not isinstance(value, str) or len(value) > 120 or not value.endswith((")", "）")):
                continue
            match = _ANNOTATED.fullmatch(value.strip())
            if match and match[2] in ("", spec[1]):
                notes.append(dict(row_index=i, field=key, original=value, note=match[3]))
                row[key] = match[1] + match[2]
    if notes:
        result.setdefault("template_normalization", {})["measure_notes"] = notes


_NUMBER = r"(?:0|[1-9][0-9]{0,11})"
_ZERO = re.compile(
    r"(?:(?:无|零|没有)(?:疫情新增|新增(?:病例|确诊(?:[、与和]疑似(?:与无症状感染者)?)?(?:病例)?))"
    r"|新增确诊(?:病例)?(?:[、,](?:新增)?(?:疑似|死亡|境外输入|无症状感染者)(?:病例)?)*"
    r'[“"]?(?:全零报告|均为零)[”"]?)'
)
_OTHER = re.compile(rf"(?:另有|新增|仅[有存]?)?{_NUMBER}例(?:本土|境外输入)?"
                    r"(?:疑似病例|无症状感染者)(?:解除隔离)?")
_CATEGORY = re.compile(
    rf"(?:新增)?({_NUMBER})例(境外输入|(?:[\u3400-\u9fff]{{1,12}}疫情关联)?本土)(?:确诊)?(?:病例)?"
    r"(?:\((?:来自|均为)[\u3400-\u9fff、]{1,40}\))?"
)
_DATE = re.compile(r"(?<!\d)(?:(?:19|20)\d{2}[年./-]\d{1,2}[月./-]\d{1,2}日?|\d{1,2}月\d{1,2}日)")
_SUMMARY = re.compile(rf"全国(?:当日)?新增确诊(?:病例)?({_NUMBER})例")
_DISPUTED = re.compile(r"更正|修订|修正|改为|实为|误报|漏报|待核实|待确认|并非|不实|有误|撤回|撤销")
_SUBREGION = re.compile(r"[\u3400-\u9fff]{1,14}(?:市|县|区|州|镇|乡|街道)")
_REGION = re.compile(r"[\u3400-\u9fff]{1,30}(?:省|市|自治区|特别行政区|州|县)")
_NEW_CASES = {"新增确诊病例数", "新增确诊数", "新增病例数", "当日新增确诊病例数"}
_CASES = {"病例数", "确诊病例数"}
_CASE_CONTEXT = re.compile(r"病例|新增确诊|确诊(?:数|人数|为)|无疫情新增|[\d零一二三四五六七八九十百千万两]+例"
                           r"|更正|修正|修订|改为|实为|误报|漏报|待核实|待确认")


class _Report(NamedTuple):
    index: int
    location: str
    day: date
    selector: str
    shared: dict
    regional_names: dict
    other_counts: set


def _compact(value):
    return "".join(unicodedata.normalize("NFKC", str(value)).split())


def _count(value):
    """Return (count, lower_bound_only). Never take a number from arbitrary prose."""
    if is_blank(value) or len(str(value)) > 180:
        return None
    text = _compact(value).rstrip("。")
    if re.fullmatch(rf"{_NUMBER}例?", text):
        return int(text.removesuffix("例")), False
    parts = re.split("[,;]", text)
    if all(_OTHER.fullmatch(part) for part in parts[1:]):
        if _ZERO.fullmatch(parts[0]):
            return 0, False
        if re.fullmatch(r"(?:无本土新增|无新增本土|无新增境外输入)确诊病例", parts[0]):
            return 0, True
        match = re.fullmatch(rf"(?:新增(?:确诊(?:病例)?|病例)?({_NUMBER})例"
                             rf"|新增({_NUMBER})例(?:确诊)?病例)", parts[0])
        if match:
            return int(match[1] or match[2]), False

    # Local and imported cases are disjoint. A single category is only a
    # lower bound until the source's total checks out for the entire report.
    if "病例" not in text and "确诊" not in text:
        return None
    single = _CATEGORY.fullmatch(text)
    if single:
        return int(single[1]), True
    categories = {}
    for part in re.split("[、,]", text):
        match = _CATEGORY.fullmatch(part)
        if not match:
            return None
        category = "本土" if match[2].endswith("本土") else "境外输入"
        if category in categories:
            return None
        categories[category] = int(match[1])
    return sum(categories.values()), len(categories) == 1


def _reported_count(paragraph, *, exclude_other=None):
    """Read a single dated case statement independently of the suggested number."""
    dates = list(_DATE.finditer(paragraph))
    if len(dates) != 1:
        return None
    stamp = dates[0]
    before, after = paragraph[:stamp.start()], paragraph[stamp.end():]
    # Stop at a distinct testing metric or a sentence boundary, never at an
    # arbitrary comma which might introduce another category of new cases.
    boundary = re.search(r"[。！？]|[,;](?=(?:当日|当天|单日)?(?:核酸)?(?:检测|采样|筛查))", after)
    statement, rest = (after[:boundary.start()], after[boundary.end():]) if boundary else (after, "")
    if _CASE_CONTEXT.search(before) or _CASE_CONTEXT.search(rest):
        return None
    statement = re.sub(r"^[,:]?(?:报告|通报|实现)?", "", statement)
    # Place-of-origin annotations on asymptomatic contacts are not part of
    # the confirmed count. Do not discard numbers or competing case claims.
    annotation = re.search(r"(?<=无症状感染者)\(((?:均为|来自)[\u3400-\u9fff、,]{1,64})\)$", statement)
    if annotation and not _CASE_CONTEXT.search(annotation[1]):
        statement = statement[:annotation.start()]
    if not re.search(r"新增|确诊|病例", statement):
        return None
    count = _count(statement)
    if count and count[0] == 0 and exclude_other:
        # A model can copy a separately reported suspected or asymptomatic
        # count into the confirmed column. Require that exact second clause.
        parts = re.split("[,;]", statement)
        if len(parts) != 2 or not _OTHER.fullmatch(parts[1]):
            return None
        if int(re.search(_NUMBER, parts[1])[0]) != exclude_other:
            return None
    # As with quoted descriptions, a category alone remains a lower bound.
    # The caller also requires the sum of all details to equal the source total.
    return count[0] if count else None


def _day(text, year=None):
    if not _DATE.fullmatch(text):
        return None
    parts = [int(n) for n in re.findall(r"\d+", text)]
    if len(parts) == 2:
        if not year:
            return None
        parts.insert(0, year)
    try:
        return date(*parts)
    except ValueError:
        return None


def _continent(value):
    match = re.fullmatch(r"[a-zA-Z]+\(([\u3400-\u9fff]{1,6}洲)\)", _compact(value))
    if match:
        return match[1]
    text = _compact(value)
    return text if re.fullmatch(r"[\u3400-\u9fff]{1,6}洲", text) else None


def _report(rows, counts, source, area, continent, day, cases, measures):
    """Prove that a sparse row is the parent of one dated set of details."""
    if not (source and area and continent and day and measures and 3 <= len(rows) <= 512):
        return None
    if not all(counts):
        return None
    sparse = [i for i, row in enumerate(rows) if all(is_blank(row.get(k)) for k in measures)]
    if len(sparse) != 1:
        return None
    index = sparse[0]
    parent = rows[index]
    total, partial = counts[index]
    country = _compact(parent.get(area, ""))
    location = _continent(parent.get(continent, ""))
    reported = _day(_compact(parent.get(day, "")))
    if not country or _REGION.fullmatch(country) or not location or not reported or partial:
        return None
    subtotal = sum(count for i, (count, _) in enumerate(counts) if i != index)
    if subtotal < total:
        return None
    details = {}
    regional_names = {}
    for i, row in enumerate(rows):
        if i == index:
            continue
        name = _compact(row.get(area, ""))
        # A combined country/region field may be split into two columns in
        # just one chunk. Keep the country unless every detail is proved.
        if normalize_header(area) in ("国家地区", "国家或地区"):
            district = row.get("地区")
            if not is_blank(district) and _compact(district) != name:
                if name != country or not _REGION.fullmatch(_compact(district)):
                    return None
                name = _compact(district)
                regional_names[i] = district
        if not _REGION.fullmatch(name) or name in details:
            return None
        if not is_blank(row.get(continent)) and _continent(row[continent]) != location:
            return None
        if _day(_compact(row.get(day, "")), reported.year) != reported:
            return None
        details[name] = i

    # A country name or a matching sum alone is not evidence of a hierarchy.
    # Require one explicit national total, its location, and the quoted details
    # in separate paragraphs in this same single-day source.
    blocks = source.get("cell_index", {}).get("__blocks__", ())
    anchors = [b for b in blocks if b.get("type") == "paragraph" and b.get("text")]
    paragraphs = [_compact(b["text"]) for b in anchors]
    summaries = [(i, m) for i, text in enumerate(paragraphs) for m in _SUMMARY.finditer(text)]
    if len(summaries) != 1:
        return None
    start, match = summaries[0]
    heading = paragraphs[start]
    if (any(_DISPUTED.search(p) for p in paragraphs)
            or _CASE_CONTEXT.search(heading[:match.start()].rsplit("。", 1)[-1])
            or re.search(r"(?:新增确诊|确诊病例数|确诊数)(?:病例)?(?:为)?\d+例", heading[match.end():])):
        return None
    region = rf"(?:[A-Za-z]+\()?{re.escape(location)}\)?"
    named = re.escape(country)
    relationship = rf"{region}的{named}|{named}(?:地处|位于|属于){region}|{named}\({region}\)"
    if (int(match[1]) != total or not re.search(relationship, heading)
            or not any(_day(m[0]) == reported for m in _DATE.finditer(heading))):
        return None
    if any(_day(m[0], reported.year) != reported for p in paragraphs for m in _DATE.finditer(p)):
        return None
    if any(int(y) != reported.year for p in paragraphs for y in re.findall(r"((?:19|20)\d\d)年", p)):
        return None
    body = paragraphs[start + 1:]
    shared = {}
    other_counts = set()
    claimed = set()
    for name, i in details.items():
        matches = [j for j, p in enumerate(body) if p.startswith(name)]
        if len(matches) != 1 or matches[0] in claimed:
            return None
        claimed.add(matches[0])
        paragraph = body[matches[0]]
        stamp = _DATE.search(paragraph)
        if stamp is None or _SUBREGION.match(paragraph[len(name):stamp.start()]):
            return None
        quote = _compact(rows[i][cases])
        if re.fullmatch(rf"{_NUMBER}例?", quote):
            expected = counts[i][0]
            if _reported_count(paragraph) != expected:
                if (not expected or other_counts or subtotal - total != expected
                        or _reported_count(paragraph, exclude_other=expected) != 0):
                    return None
                other_counts.add(i)
        elif not re.search(r"(?<!\d)" + re.escape(quote) + r"(?!\d|疑似|无症状)", paragraph):
            return None
        # A compact reply can already contain the shared year or continent.
        # Trace these to the report when the detail itself does not state them.
        shared[i] = []
        if location not in paragraph and _compact(rows[i].get(continent, "")) in heading:
            shared[i].append(continent)
        if not any(_day(m[0]) for m in _DATE.finditer(paragraph)):
            shared[i].append(day)
    if subtotal != total and not other_counts:
        return None
    selector = str(anchors[start].get("selector") or "")
    return _Report(index, location, reported, selector if re.fullmatch(r"p[0-9]+", selector) else "",
                   shared, regional_names, other_counts)


def normalize_template_rows(result, headers, requirement="", *, source=None):
    """Normalize matching model rows in place before filtering and trace assignment."""
    rows = result.get("rows")
    if result.get("mode") != "rows" or not headers or not rows:
        return
    if not any(normalize_header(h) in _NEW_CASES | _CASES for h in headers):
        return
    if re.search(r"累计|现有|现存|疑似|无症状|本土|境外|死亡|原文|原样|病例描述|病例详情", requirement or ""):
        return
    columns = result.get("columns") or list(dict.fromkeys(k for r in rows for k in r))
    mapping = match_headers(headers, columns)

    def column(labels, names=None):
        choices = [mapping[k] if names is None else k for k in (mapping if names is None else names)
                   if normalize_header(k) in labels]
        return choices[0] if len(choices) == 1 else None

    cases = column(_NEW_CASES)
    day = column({"日期", "报告日期", "统计日期", "date"}, columns)
    daily = column({"每日检测数", "每日检测量", "单日检测数", "当日检测数", "日检测量"})
    if not cases and day and daily:
        cases = column(_CASES)
    if not cases:
        return
    area = column({"国家地区", "国家或地区", "地区", "区域"})
    continent = column({"大洲", "所属大洲", "洲别"})
    measures = [k for k in mapping.values() if k not in (area, continent, cases, day)]
    counts = [_count(row.get(cases)) for row in rows]
    report = None
    if not re.search(r"全国|汇总|总计|合计|保留所有行|按国家", requirement or ""):
        report = _report(rows, counts, source, area, continent, day, cases, measures)
    stats = {"case_counts": 0, "inherited_continents": 0, "completed_dates": 0, "summaries_removed": 0}
    for i, (row, count) in enumerate(zip(rows, counts)):
        if report:
            if i == report.index:
                continue
            if i in report.regional_names:
                row[area] = report.regional_names[i]
                stats["regional_names"] = len(report.regional_names)
            if i in report.other_counts:
                stats["excluded_other_count"] = dict(row_index=i - (i > report.index), original=row[cases])
                row[cases] = "0例"
                count = (0, False)
            inherited = dict.fromkeys(report.shared[i], report.selector)
            if is_blank(row.get(continent)):
                row[continent] = report.location
                stats["inherited_continents"] += 1
                inherited[continent] = report.selector
            if not _day(_compact(row[day])):
                row[day] = report.day.isoformat()
                stats["completed_dates"] += 1
                inherited[day] = report.selector
            if inherited:
                # Prepared source only. Row identities survive filtering; neither
                # identifiers nor additional source text enter the result.
                source.setdefault("_inherited_blocks", {})[id(row)] = inherited
        if count and (report or not count[1]):
            value = row[cases]
            if isinstance(value, str) and not re.fullmatch(rf"{_NUMBER}例?", value):
                row[cases] = f"{count[0]}例"
                stats["case_counts"] += 1
    if report:
        parent = report.index
        del rows[parent]
        stats["summaries_removed"] = 1
        if "row_count" in result:
            result["row_count"] = len(rows)
        repairs = result.get("numeric_source_repair")
        if repairs and repairs.get("items"):
            repairs["items"] = [dict(item, row_index=i - (i > parent)) for item in repairs["items"]
                                if (i := item["row_index"]) != parent]
    if any(stats.values()):
        result["template_normalization"] = stats
