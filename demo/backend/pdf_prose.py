"""Scope PDF review to independently identifiable records in repetitive prose."""
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
import re

from backend.template_normalization import measure
from backend.template_matching import is_blank
from backend.pdf_tables import PAGE_FIELDS

_NAME = re.compile(r"(?:.*(?:名称|编号|编码)|城市名?|姓名|公司名|地区|企业名|项目名|ID|Code|Name|City)", re.I)
_SCALAR = re.compile(r"([+-]?(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)?)([^\d.,，]*)")
_MARKERS = re.compile(r"\[--- 第 \d+ 页 / 共 \d+ 页 ---\]|【文本】")
_SPACES = re.compile(r"\s+")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?:\D|$))")
_NUMBERS = re.compile(r"(?<![\d.+-])[+-]?\d+(?:\.\d+)?")
_END = re.compile(r"[^。！？]+[。！？]?")


def comparison_value(header, value):
    """Remove only the unit explicitly declared by this column. Never change the cell."""
    text = _SPACES.sub("", str(value))
    spec = measure(header)
    if spec:
        match = _SCALAR.fullmatch(text)
        if match and match[2] in ("", spec[1]):
            return match[1].replace(",", "").replace("，", "")
    return text


def identity(headers):
    candidates = [k for k in headers if _NAME.fullmatch(k)]
    return candidates[0] if len(candidates) == 1 else None


def _matches(sentence, name, values):
    if _SPACES.sub("", name) not in sentence:
        return False
    for header, value in values.items():
        if not _NUMBERS.fullmatch(value):
            return False
        label, unit = measure(header)
        # Reject a suffix of a larger amount and a change of scale or sign.
        suffix = re.escape(unit) + (r"(?!元|美元|吨|户|件|个)" if unit in ("万", "亿") else "")
        if not re.search(r"(?<![\d.+-])" + re.escape(value) + suffix, sentence):
            return False
        # Two columns may share a currency. Prefer a directly labelled amount
        # over the presence of a different, unrelated figure in that sentence.
        explicit = re.findall(re.escape(label) + r"(?:为|达|达到|高达|[:：])?([+-]?\d+(?:\.\d+)?)" + suffix, sentence)
        if explicit and explicit != [value]:
            return False
    return True


def _labelled(sentence, name, header, value):
    """A blank can only be filled by the amount directly attached to its label."""
    label, unit = measure(header)
    if not _NUMBERS.fullmatch(value) or sentence.count(label) != 1:
        return False
    before, after = sentence.split(label)
    if before and before[-1] not in "，,；;、:：" and not before.endswith(_SPACES.sub("", name)):
        return False
    # A prefix of a range, rate or qualified estimate is not an exact value.
    return bool(re.match(r"(?:为|达|达到|高达|[:：])?" + re.escape(value + unit) +
                         r"(?=$|[，,。；;、！？])", after))


@dataclass
class ProseReview:
    key: str
    positions: dict
    verified: int
    fragments: list
    recovered: set = field(default_factory=set)

    def scope(self, text):
        """Bind replies to the exact sentences sent in this request."""
        body = "\n\n" + text + "\n\n"
        scoped = [f for f in self.fragments if "\n\n" + f["text"] + "\n\n" in body]
        if not scoped or "\n\n".join(f["text"] for f in scoped) != text:
            raise ValueError("Ambiguous PDF review chunk")
        return scoped

    def _location(self, row, headers):
        name = row.get(self.key)
        if not isinstance(name, str) or not name.strip() or set(row).difference(headers, PAGE_FIELDS):
            return None
        values = {h: comparison_value(h, row[h]) for h in headers if h != self.key and not is_blank(row.get(h))}
        if name in self.positions:
            position = self.positions[name]
            fragment = next((f for f in self.fragments if f["index"] == position), None)
            if not fragment:
                return None
            missing = set(fragment["fields"][1:]).intersection(values)
            if not missing or not _matches(fragment["compact"], name, values):
                return None
            if not all(_labelled(fragment["compact"], name, h, values[h]) for h in missing):
                return None
            return position
        # Only an unclaimed source sentence can contribute a new complete row.
        if len(values) != len(headers) - 1:
            return None
        hits = [f["index"] for f in self.fragments if _matches(f["compact"], name, values)]
        return hits[0] if len(hits) == 1 and hits[0] not in self.positions.values() else None

    def supports(self, row, headers, scope=None):
        position = self._location(row, headers)
        return position is not None and (scope is None or position in scope)

    def order(self, rows):
        # Only place uniquely located records. Never sort ambiguous or other data.
        if len(rows) == len(self.positions) and {row.get(self.key) for row in rows} == set(self.positions):
            rows.sort(key=lambda row: self.positions[row[self.key]])

    def reconcile(self, base, supplements, headers):
        """Fill blanks only from a single consistent source sentence, without changing base rows."""
        out = list(base)
        accepted = []
        by_name = {row[self.key]: i for i, row in enumerate(base)}
        candidates = defaultdict(list)
        for row in supplements:
            candidates[row.get(self.key)].append(row)
        repaired = conflicts = 0
        for name, records in candidates.items():
            if not name or any(len({comparison_value(h, r[h]) for r in records if not is_blank(r.get(h))}) > 1
                               for h in headers):
                conflicts += 1
                continue
            extra = records[0]
            location = self._location(extra, headers)
            if location is None or any(self._location(r, headers) != location for r in records[1:]):
                conflicts += 1
                continue
            if name not in by_name:
                accepted.append(extra)
                self.positions[name] = location
                self.recovered.add(location)
                continue
            pos = by_name[name]
            old = base[pos]
            # Base identity and at least two existing values were verified when
            # the plan was built. No need to ask the model to repeat them.
            values = {h: r[h] for r in records for h in headers if h != self.key and not is_blank(r.get(h))}
            same = [h for h in values if not is_blank(old.get(h))]
            if any(comparison_value(h, old[h]) != comparison_value(h, values[h]) for h in same):
                conflicts += 1
                continue
            fills = {h: v for h, v in values.items() if is_blank(old.get(h))}
            if fills:
                out[pos] = {**old, **fills}
                repaired += len(fills)
                if all(not is_blank(out[pos].get(h)) for h in headers):
                    self.recovered.add(location)
        return out, accepted, repaired, conflicts


def review_prose(pages, rows, headers):
    """Require one unique named record per numeric sentence with multiple recurring labels.

    Return None for mixed layouts, ambiguous keys, unverifiable values or incomplete
    evidence. In those cases the caller retains its normal page-based review.
    """
    if not (3 <= len(headers) <= 24 and 2 <= len(rows) <= 20000):
        return None
    key = identity(headers)
    measures = {h: measure(h) for h in headers if h != key}
    if not key or not all(measures.values()) or len({v[0] for v in measures.values()}) != len(measures):
        return None
    keys = set(headers)
    text, ends = [], []
    offset = 0
    for page in pages:
        body = _MARKERS.sub("", page["text"])
        if "|" in body or "[表格 " in body:
            return None
        text.append(body)
        offset += len(body)
        ends.append(offset)
    # An inverted index avoids searching every source paragraph for every row.
    candidates = []
    numbers = defaultdict(set)
    for m in _END.finditer("".join(text)):
        raw = m[0].strip()
        s = _THOUSANDS.sub("", _SPACES.sub("", raw))
        nums = set(_NUMBERS.findall(s))
        labels = sum(label in s for label, unit in measures.values())
        if labels < 2:
            if len(nums) >= 2 and (labels or sum(unit in s for unit in {v[1] for v in measures.values()}) >= 2):
                return None
            continue
        if len(s) > 1200 or sum(s.count(label) > 1 for label, unit in measures.values()) >= 2:
            return None
        for number in nums:
            numbers[number].add(len(candidates))
        first, last = bisect_left(ends, m.start()+1), bisect_left(ends, m.end())
        candidates.append((s, raw, [p["page"] for p in pages[first:last+1]]))
    if len(candidates) < len(rows):
        return None
    positions, verified, claimed, missing = {}, set(), set(), {}
    names = set()
    for row in rows:
        name = row.get(key)
        if not isinstance(name, str) or not name.strip() or not set(row) <= keys:
            return None
        compact_name = _SPACES.sub("", name)
        if compact_name in names:
            return None
        names.add(compact_name)
        values = {h: comparison_value(h, row[h]) for h in measures if not is_blank(row.get(h))}
        if len(values) < 2 or any(v not in numbers for v in values.values()):
            return None
        matches = min((numbers[v] for v in values.values()), key=len)
        if len(matches) > 256:
            return None
        found = []
        for i in matches:
            if _matches(candidates[i][0], name, values):
                found.append(i)
        if len(found) != 1 or found[0] in claimed:
            return None
        pos = positions[name] = found[0]
        claimed.add(pos)
        if len(values) == len(measures):
            verified.add(pos)
        else:
            missing[pos] = [key, *(h for h in measures if h not in values)]
    fragments = [dict(page=nums[0], pages=nums, text=raw, chars=len(raw), compact=s, index=i,
                      fields=missing.get(i, headers))
                 for i, (s, raw, nums) in enumerate(candidates) if i not in verified]
    if len(fragments) > 128:
        return None
    return ProseReview(key, positions, len(verified), fragments)
