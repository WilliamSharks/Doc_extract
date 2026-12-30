"""Lossless model view of repeated, explicitly labelled numerical paragraphs."""
from dataclasses import dataclass
import re

from backend.pdf_prose import identity
from backend.template_normalization import measure

_NUMBER = r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_VALUES = re.compile(_NUMBER)
_NAME = re.compile(r"([\u3400-\u9fffA-Za-z]{2,24})(?:\s*(?:19|20)\d\d年)?\s*")
_RESERVED = re.compile(r"[\t│□◆|<>]|【表格|\[--- 第 |【同句式明细】|更正|勘误|作废|修正|订正|"
                       r"修订(?:后|为|值|至)|另列|另附|补录|补充|同(?:一模板)?顺序|同序|以此为准")
_YEAR = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}\s*年")
# Keep a layout within the service's ordinary prose and response budgets.
_MIN_ROWS = 8
_MAX_ROWS = 32
_LAYOUT = "【同句式明细】每个◆行的各项用│分隔，按顺序代入下式的□。其余原文保持原位置。\n"


@dataclass(frozen=True)
class ParagraphBatch:
    text: str
    headers: tuple
    expected: tuple
    units: tuple

    def matches(self, rows):
        """Accept only a complete, ordered, exact match. Never synthesize a missing value."""
        if not isinstance(rows, list) or len(rows) != len(self.expected):
            return False
        for row, expected in zip(rows, self.expected):
            if not isinstance(row, dict) or set(row) != set(self.headers):
                return False
            if row[self.headers[0]] != expected[0]:
                return False
            for col, wanted, units in zip(self.headers[1:], expected[1:], self.units):
                value = str(row[col]).strip()
                for suffix in units:
                    if value.endswith(suffix):
                        value = value[:-len(suffix)].rstrip()
                        break
                if not _VALUES.fullmatch(value) or value.replace(",", "") != wanted.replace(",", ""):
                    return False
        return True


def _units(label, unit):
    if label.endswith(("人口", "人数")) and unit in ("万", "亿"):
        return unit + "人", unit
    return (unit,)


def _column(label, unit):
    # Some headings use a longer label for a total or give the scale of a
    # population in place of the full unit. Never convert a number or scale.
    name = re.escape(label)
    if label.endswith("总量") and len(label) >= 4:
        name = re.escape(label[:-2]) + "(?:总量)?"
    suffix = "(?:" + "|".join(map(re.escape, _units(label, unit))) + ")"
    return re.compile(name + r"\s*(?:为|达|达到|约为|约|[:：])?\s*(" + _NUMBER + r")\s*" +
                      suffix + r"(?=[，；。！？,;]|$)")


def plan(text, headers, *, budget, limit, estimate):
    """Try one compact request only for a small set of identical sentence layouts.

    Preserve every paragraph, including introductions, unlabelled text and
    commentary. The original text is still the source of truth for retries.
    """
    if (not 4000 < len(text) <= 6800 or not 4 <= len(headers) <= 8
            or identity(headers) != headers[0] or _RESERVED.search(text)):
        return None
    specs = [measure(h) for h in headers[1:]]
    if not all(specs) or len({s[0] for s in specs}) != len(specs):
        return None
    patterns = [_column(*s) for s in specs]
    allowed_units = tuple(_units(*s) for s in specs)
    unit_names = {unit for choices in allowed_units for unit in choices}
    units = "|".join(map(re.escape, sorted(unit_names, key=len, reverse=True)))
    amount = re.compile(_NUMBER + r"\s*(?:" + units + r")(?![亿万千百元美人吨户件个])")
    fixed = None
    periods = set()
    body, anchors = [], []
    used = 12 + sum(estimate(h) + 3 for h in headers)
    other = covered = enumerations = 0
    names = set()
    for line in text.split("\n"):
        if len(line) > 512:
            return None
        matches = [list(pattern.finditer(line)) for pattern in patterns]
        if not any(matches):
            # Reserve space for other candidates. Do not combine dense lists,
            # separate measurement lines or partially labelled rows.
            count = len(_VALUES.findall(line))
            labelled = any(label in "".join(line.split()) for label, _ in specs)
            amounts = amount.findall(line)
            if (labelled or count >= 4 or line.count("、") > 24 or len(amounts) > 1
                    or (amounts and ("、" not in line or not line.endswith(("。", "！", "？"))))):
                return None
            other += max(4 + 6 * count, estimate(line) / 4)
            enumerations += line.count("、")
            body.append(line)
            continue
        if not all(len(group) == 1 for group in matches):
            return None
        fields = [m[0] for m in matches]
        if any(a.end() > b.start() for a, b in zip(fields, fields[1:])):
            return None
        if any(line[:m.start()].rstrip().endswith(("非", "不含", "不包括", "并非", "不计", "扣除", "排除"))
               for m in fields):
            return None
        name = _NAME.fullmatch(line[:fields[0].start()])
        if not name or name[1] in names or name.end(1) == name.end():
            return None
        names.add(name[1])
        periods.update("".join(y.split()) for y in _YEAR.findall(line))
        tail = line[fields[-1].end():]
        if (len(periods) > 1 or amount.search(tail) or len(_VALUES.findall(tail)) > 2
                or any(label in "".join(tail.split()) for label, _ in specs)):
            return None
        # Only factor out literal text shared byte-for-byte across every
        # detail. Unrequested numbers (e.g. rates) and the tail stay in place.
        prefix = line[name.end():fields[-1].end()]
        numbers = list(_VALUES.finditer(prefix))
        if len(numbers) > 2 * len(headers):
            return None
        parts = _VALUES.split(prefix)
        # Keep the reporting period literal. Mixed periods use normal chunks.
        parts[0] = line[name.end(1):name.end()] + parts[0]
        if fixed is None:
            fixed = parts
            body.append(_LAYOUT + "□" + "□".join(parts) + "□")
        elif fixed != parts:
            return None
        values = [name[1], *(m[0] for m in numbers), tail]
        body.append("◆" + "│".join(values))
        anchors.append((name[1], *(m[1] for m in fields)))
        covered += len(line)
        used += max(12 + 11 * len(headers), 6 * len(numbers) + 4 * len(headers),
                    estimate(name[1]) + sum(estimate(m[1]) for m in fields) + 6 * (len(headers) + 1))
    if (not _MIN_ROWS <= len(anchors) <= _MAX_ROWS or 2 * covered < len(text)
            or used + max(other, 7 * enumerations) > budget):
        return None
    view = "\n".join(body)
    if len(view) > limit or len(view) > 0.9 * len(text):
        return None
    return ParagraphBatch(view, tuple(headers), tuple(anchors), allowed_units)
