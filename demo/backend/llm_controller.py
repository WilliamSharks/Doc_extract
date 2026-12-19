
import json
import os
import re
import threading
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from contextvars import copy_context
from time import monotonic
from typing import Any, Dict, List, Tuple, Union

from backend.file_storage import ensure_parse_active
from backend.llm_gateway import (
    build_openai_client,
    model_kwargs_from_engine,
    normalize_provider_name,
    redact_model_text,
)
from backend.parser import READ_ERROR, extract_all_text, require_document_text
from backend.model_endpoint import ModelRequestError, model_request_errors, model_request_timeout
from backend.model_limits import chunk_budget
from backend.generic_regex_rule_library import GenericRegexRuleLibrary, find_nearby_value_candidates

PARA_TARGET_CHARS = int(os.getenv("PARA_TARGET_CHARS", "1400"))
PARA_MAX_CHARS = int(os.getenv("PARA_MAX_CHARS", "1800"))
PARA_MIN_CHARS = int(os.getenv("PARA_MIN_CHARS", "700"))
PARA_OVERLAP_CHARS = int(os.getenv("PARA_OVERLAP_CHARS", "120"))

PARA_CPU_WORKERS = int(os.getenv("PARA_CPU_WORKERS", "2"))
PARA_REQUEST_WORKERS = int(os.getenv("PARA_REQUEST_WORKERS", "3"))
PARA_MAX_OUTPUT_TOKENS = int(os.getenv("PARA_MAX_OUTPUT_TOKENS", "1400"))

RULE_WINDOW = int(os.getenv("RULE_WINDOW", "40"))
RULE_MIN_FIELD_HITS = int(os.getenv("RULE_MIN_FIELD_HITS", "1"))
RULE_ALLOW_SKIP_LLM = os.getenv("RULE_ALLOW_SKIP_LLM", "0") == "1"
MERGE_ENABLE_SOFT = os.getenv("MERGE_ENABLE_SOFT", "0") == "1"
STRUCTURE_FIRST_CHUNKING = os.getenv("STRUCTURE_FIRST_CHUNKING", "1") == "1"
STRUCTURE_GROUP_TARGET = int(os.getenv("STRUCTURE_GROUP_TARGET", "8"))
# Spawning a process for one lightweight chunking call is normally slower than
# direct execution. Keep the old path opt-in for compatibility/debugging.
PARA_USE_PROCESS_POOL = os.getenv("PARA_USE_PROCESS_POOL", "0") == "1"

JsonType = Union[dict, list]

# The rule library contains dozens of compiled patterns. Reuse one immutable
# default instance across requests instead of recompiling it for every chunk.
_RULE_LIBRARY = GenericRegexRuleLibrary()


def _clean_text(text: str) -> str:
    text = str(text or "").replace("\r", "\n").replace("\u3000", " ")
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def _split_paragraphs(text: str) -> List[str]:
    text = _clean_text(text)
    if not text:
        return []
    parts = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    if len(parts) <= 1:
        parts = [p.strip() for p in text.split("\n") if p.strip()]
    return parts


def _split_long_paragraph(paragraph: str, hard_limit: int) -> List[str]:
    paragraph = _clean_text(paragraph)
    if len(paragraph) <= hard_limit:
        return [paragraph]

    pieces: List[str] = []
    current = ""
    sentences = re.split(r"(?<=[。！？；;.!?])", paragraph)
    sentences = [s.strip() for s in sentences if s.strip()]

    for sentence in sentences:
        if not current:
            current = sentence
            continue
        if len(current) + len(sentence) <= hard_limit:
            current += sentence
        else:
            pieces.append(current)
            current = sentence

    if current:
        pieces.append(current)

    if not pieces:
        return [paragraph[i:i + hard_limit] for i in range(0, len(paragraph), hard_limit)]

    return pieces


def _build_balanced_chunks(paragraphs: List[str]) -> List[str]:
    normalized_parts: List[str] = []
    for p in paragraphs:
        normalized_parts.extend(_split_long_paragraph(p, PARA_MAX_CHARS))

    if not normalized_parts:
        return []

    chunks: List[str] = []
    current = ""

    for part in normalized_parts:
        part = _clean_text(part)
        if not part:
            continue

        if not current:
            current = part
            continue

        proposed_len = len(current) + 2 + len(part)
        if proposed_len <= PARA_TARGET_CHARS:
            current = f"{current}\n\n{part}"
        elif len(current) < PARA_MIN_CHARS and proposed_len <= PARA_MAX_CHARS:
            current = f"{current}\n\n{part}"
        else:
            chunks.append(current)
            current = part

    if current:
        chunks.append(current)

    if len(chunks) >= 2 and len(chunks[-1]) < PARA_MIN_CHARS:
        tail = chunks.pop()
        prev = chunks.pop()
        combined = f"{prev}\n\n{tail}"
        if len(combined) <= PARA_MAX_CHARS:
            chunks.append(combined)
        else:
            split_at = max(len(combined) // 2, PARA_MIN_CHARS)
            left = combined[:split_at].strip()
            right = combined[split_at:].strip()
            if left:
                chunks.append(left)
            if right:
                chunks.append(right)

    if PARA_OVERLAP_CHARS > 0 and len(chunks) > 1:
        overlapped: List[str] = []
        for i, chunk in enumerate(chunks):
            if i == 0:
                overlapped.append(chunk)
            else:
                prefix = chunks[i - 1][-PARA_OVERLAP_CHARS:].strip()
                overlapped.append((prefix + "\n\n" + chunk).strip() if prefix else chunk)
        chunks = overlapped

    return [c for c in chunks if _clean_text(c)]


def _split_structured_blocks(text: str) -> List[str]:
    text = _clean_text(text)
    if not text:
        return []

    # 优先识别“单条记录连续枚举”的文本：例如“对象名 + 指标值”反复出现的报告正文。
    record_patterns = [
        r'(?=(?:^|\n)([\u4e00-\u9fffA-Za-z0-9·\-（）()]{2,30})\s+GDP\s*总量\s*[0-9,\.]+\s*亿元)',
        r'(?=(?:^|\n)([\u4e00-\u9fffA-Za-z0-9·\-（）()]{2,30})\s+(?:总量|金额|数量|收入|支出|人口|面积|产值)[^\n]{0,60}[0-9,\.]+)',
        r'(?=(?:^|\n)(?:\d+[.、]|[（(]?[一二三四五六七八九十]+[)）]、?))',
    ]

    for pattern in record_patterns:
        try:
            matches = list(re.finditer(pattern, text, re.M))
        except re.error:
            matches = []
        if len(matches) >= 8:
            blocks: List[str] = []
            for i, m in enumerate(matches):
                start = m.start()
                end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
                block = text[start:end].strip()
                if block:
                    blocks.append(block)
            if len(blocks) >= 8:
                return blocks

    # 其次按明显结构边界切：双换行、编号项、项目符号。
    pieces = [p.strip() for p in re.split(r'\n{2,}', text) if p.strip()]
    if len(pieces) >= 4:
        return pieces

    lines = [x.strip() for x in text.split('\n') if x.strip()]
    numbered = []
    current = []
    marker_re = re.compile(r'^(?:\d+[.、]|[（(]?[一二三四五六七八九十]+[)）]、?|[-•])')
    for line in lines:
        if marker_re.match(line) and current:
            numbered.append('\n'.join(current).strip())
            current = [line]
        else:
            current.append(line)
    if current:
        numbered.append('\n'.join(current).strip())
    if len(numbered) >= 4:
        return numbered

    return []


def _group_structured_blocks(blocks: List[str], group_target: int = STRUCTURE_GROUP_TARGET) -> List[str]:
    blocks = [_clean_text(x) for x in blocks if _clean_text(x)]
    if not blocks:
        return []

    grouped: List[str] = []
    current: List[str] = []
    current_len = 0
    for block in blocks:
        block_len = len(block)
        if current and (len(current) >= group_target or current_len + block_len > PARA_MAX_CHARS * 2):
            grouped.append('\n\n'.join(current).strip())
            current = [block]
            current_len = block_len
        else:
            current.append(block)
            current_len += block_len
    if current:
        grouped.append('\n\n'.join(current).strip())
    return grouped


def _prepare_chunks(document_text: str) -> List[str]:
    text = _clean_text(document_text)
    if STRUCTURE_FIRST_CHUNKING:
        structured_blocks = _split_structured_blocks(text)
        grouped = _group_structured_blocks(structured_blocks)
        if grouped:
            return grouped

    paragraphs = _split_paragraphs(text)
    return _build_balanced_chunks(paragraphs)


def _normalize_text_value(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    text = text.replace("\u3000", " ")
    text = text.replace("（", "(").replace("）", ")")
    text = text.replace("：", ":")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s*([,，;；:：/\\|])\s*", r"\1", text)
    text = re.sub(r"\s*([()])\s*", r"\1", text)
    text = re.sub(r"(?<=\d)\s+(?=[A-Za-z\u4e00-\u9fff%])", "", text)
    text = re.sub(r"(?<=[A-Za-z\u4e00-\u9fff%])\s+(?=\d)", "", text)
    text = re.sub(r"^(约|大约|约为|约合|约计|大概|预计|接近)\s*(?=[+-]?\d)", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _safe_parse_json(text: str) -> JsonType | None:
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None

    candidates = [raw]
    if raw.startswith("```json"):
        candidates.append(raw.removeprefix("```json").removesuffix("```").strip())
    elif raw.startswith("```"):
        candidates.append(raw.removeprefix("```").removesuffix("```").strip())

    obj_start = raw.find("{")
    arr_start = raw.find("[")
    starts = [x for x in [obj_start, arr_start] if x != -1]
    if starts:
        candidates.append(raw[min(starts):].strip())

    for candidate in candidates:
        try:
            return json.loads(candidate)
        except Exception:
            continue
    return None


def _flatten_records(data: JsonType) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("rows", "items", "records", "data", "result"):
            value = data.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
        return [data]
    return []


def _record_density(record: Dict[str, Any]) -> int:
    return sum(1 for v in record.values() if _normalize_text_value(v))


def _value_score(value: Any) -> int:
    text = _normalize_text_value(value)
    if not text:
        return 0
    score = len(text)
    if re.search(r"\d", text):
        score += 3
    if re.search(r"[A-Za-z\u4e00-\u9fff]", text):
        score += 2
    return score


def _normalize_field_name(name: Any) -> str:
    return re.sub(r"\s+", " ", str(name).strip()) if name is not None else ""

def _normalize_value_for_key(value: Any) -> str:
    text = _normalize_text_value(value)
    if not text:
        return ""
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)(.*)", text)
    if not m:
        return text
    number_part, suffix = m.groups()
    try:
        number_value = float(number_part)
        if number_value.is_integer():
            normalized_number = str(int(number_value))
        else:
            normalized_number = ("%.12f" % number_value).rstrip("0").rstrip(".")
    except Exception:
        normalized_number = number_part
    return f"{normalized_number}{suffix.strip()}"


def _find_preferred_identity_fields(records: List[Dict[str, Any]]) -> List[str]:
    alias_groups = [
        ["名称", "名字", "标题", "对象", "单位", "公司", "企业", "机构", "学校", "医院", "城市", "城市名", "城市名称", "地区", "地区名称", "地市", "市", "项目"],
        ["日期", "时间", "统计日期", "报告日期", "期间", "月份", "年度"],
        ["指标", "项目", "类型", "类别", "科目", "事项"],
    ]
    actual_fields: List[str] = []
    for record in records:
        for key in record.keys():
            k = _normalize_field_name(key)
            if k and k not in actual_fields:
                actual_fields.append(k)

    matched_fields: List[str] = []
    for aliases in alias_groups:
        alias_norms = {re.sub(r"\s+", "", str(a).strip()) for a in aliases}
        hit = ""
        for field in actual_fields:
            if re.sub(r"\s+", "", field) in alias_norms:
                hit = field
                break
        if hit and hit not in matched_fields:
            matched_fields.append(hit)

    # 通用场景下，至少两个身份维度同时存在时才启用强主键。
    return matched_fields if len(matched_fields) >= 2 else []


def _infer_identity_fields(records: List[Dict[str, Any]]) -> List[str]:
    field_names: List[str] = []
    for record in records:
        for key in record.keys():
            k = _normalize_field_name(key)
            if k and k not in field_names:
                field_names.append(k)

    stats: List[Tuple[str, int, int, int]] = []
    for field in field_names:
        values = []
        for record in records:
            value = _normalize_text_value(record.get(field, ""))
            if value:
                values.append(value)

        present = len(values)
        if present == 0:
            continue

        unique_count = len(set(values))
        avg_len = int(sum(len(v) for v in values) / max(len(values), 1))
        score = present * 10 + unique_count * 3 + min(avg_len, 20)
        stats.append((field, score, unique_count, present))

    stats.sort(key=lambda x: (x[1], x[2], x[3]), reverse=True)
    return [field for field, _, _, _ in stats[:3]]


def _record_key(record: Dict[str, Any], id_fields: List[str]) -> str:
    parts = []
    for field in id_fields:
        value = _normalize_value_for_key(record.get(field, ""))
        if value:
            parts.append(f"{field}={value}")
    if parts:
        return "|".join(parts)

    normalized = {str(k): _normalize_value_for_key(v) for k, v in record.items()}
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True)


def _normalized_signature(record: Dict[str, Any]) -> str:
    normalized = {str(k): _normalize_value_for_key(v) for k, v in record.items()}
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True)


def _record_similarity_key(record: Dict[str, Any]) -> str:
    items = []
    for k, v in record.items():
        key = _normalize_field_name(k)
        val = _normalize_value_for_key(v)
        if not key or not val:
            continue
        items.append((key, val, len(val)))
    items.sort(key=lambda x: (x[2], x[0]))
    chosen = items[:3]
    return "|".join(f"{k}={v}" for k, v, _ in chosen)


def _merge_two_records(base: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, incoming_value in incoming.items():
        key = _normalize_field_name(key)
        if not key:
            continue
        base_value = merged.get(key, "")
        base_text = _normalize_text_value(base_value)
        incoming_text = _normalize_text_value(incoming_value)

        if not base_text and incoming_text:
            merged[key] = incoming_text
            continue

        if base_text and incoming_text and _value_score(incoming_text) > _value_score(base_text):
            merged[key] = incoming_text
    return merged


def _numeric_suffix(value: str) -> Tuple[str, str] | None:
    s = _normalize_text_value(value)
    if not s:
        return None
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)(.*)", s)
    if not m:
        return None
    return m.group(1), m.group(2).strip()


def _infer_constant_fill_values(records: List[Dict[str, Any]]) -> Dict[str, str]:
    from collections import Counter

    field_values: Dict[str, List[str]] = {}
    for record in records:
        for key, value in record.items():
            k = _normalize_field_name(key)
            v = _normalize_text_value(value)
            if k:
                field_values.setdefault(k, [])
                if v:
                    field_values[k].append(v)

    fill_map: Dict[str, str] = {}
    for field, values in field_values.items():
        if len(values) < 2:
            continue
        counter = Counter(values)
        value, count = counter.most_common(1)[0]
        ratio = count / max(len(values), 1)
        if ratio >= 0.8 and len(counter) <= 3:
            fill_map[field] = value
    return fill_map


def _infer_dominant_numeric_suffix(records: List[Dict[str, Any]]) -> Dict[str, str]:
    from collections import Counter

    field_suffixes: Dict[str, List[str]] = {}
    for record in records:
        for key, value in record.items():
            k = _normalize_field_name(key)
            parsed = _numeric_suffix(_normalize_text_value(value))
            if not k or not parsed:
                continue
            _, suffix = parsed
            if suffix:
                field_suffixes.setdefault(k, []).append(suffix)

    suffix_map: Dict[str, str] = {}
    for field, suffixes in field_suffixes.items():
        if len(suffixes) < 2:
            continue
        counter = Counter(suffixes)
        suffix, count = counter.most_common(1)[0]
        ratio = count / max(len(suffixes), 1)
        if suffix and ratio >= 0.7:
            suffix_map[field] = suffix
    return suffix_map


def _normalize_records_format(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not records:
        return []

    field_order: List[str] = []
    normalized_rows: List[Dict[str, Any]] = []

    for record in records:
        row: Dict[str, Any] = {}
        for key, value in record.items():
            k = _normalize_field_name(key)
            if not k:
                continue
            if k not in field_order:
                field_order.append(k)
            row[k] = _normalize_text_value(value)
        normalized_rows.append(row)

    preferred_identity_fields = _find_preferred_identity_fields(normalized_rows)
    constant_fill_map = {} if preferred_identity_fields else _infer_constant_fill_values(normalized_rows)
    dominant_suffix_map = _infer_dominant_numeric_suffix(normalized_rows)

    output: List[Dict[str, Any]] = []
    for record in normalized_rows:
        row: Dict[str, Any] = {}
        for field in field_order:
            value = _normalize_text_value(record.get(field, ""))

            if not value and field in constant_fill_map:
                value = constant_fill_map[field]

            parsed = _numeric_suffix(value)
            if parsed and field in dominant_suffix_map:
                number_part, suffix = parsed
                if not suffix:
                    value = number_part + dominant_suffix_map[field]

            row[field] = value
        output.append(row)

    return output


def _merge_json_texts_locally(raw_json_texts: List[str]) -> str:
    all_records: List[Dict[str, Any]] = []

    for raw_text in raw_json_texts:
        parsed = _safe_parse_json(raw_text)
        if parsed is None:
            continue
        all_records.extend(_flatten_records(parsed))

    if not all_records:
        return "[]"

    all_records = sorted(all_records, key=_record_density, reverse=True)
    preferred_identity_fields = _find_preferred_identity_fields(all_records)
    id_fields = preferred_identity_fields or _infer_identity_fields(all_records)
    use_soft_merge = MERGE_ENABLE_SOFT and (not bool(preferred_identity_fields))

    merged_map: Dict[str, Dict[str, Any]] = {}
    soft_index: Dict[str, str] = {}
    signature_index: Dict[str, str] = {}
    order: List[str] = []

    for record in all_records:
        normalized = {
            _normalize_field_name(k): _normalize_text_value(v)
            for k, v in record.items()
            if _normalize_field_name(k)
        }
        if not normalized:
            continue

        exact_key = _record_key(normalized, id_fields)
        soft_key = _record_similarity_key(normalized) if use_soft_merge else ""
        signature = _normalized_signature(normalized)

        if signature in signature_index:
            real_key = signature_index[signature]
            merged_map[real_key] = _merge_two_records(merged_map[real_key], normalized)
            continue

        if exact_key in merged_map:
            merged_map[exact_key] = _merge_two_records(merged_map[exact_key], normalized)
            signature_index[signature] = exact_key
            continue

        if soft_key and soft_key in soft_index:
            real_key = soft_index[soft_key]
            merged_map[real_key] = _merge_two_records(merged_map[real_key], normalized)
            signature_index[signature] = real_key
            continue

        merged_map[exact_key] = dict(normalized)
        order.append(exact_key)
        if soft_key:
            soft_index[soft_key] = exact_key
        signature_index[signature] = exact_key

    merged_records = [merged_map[k] for k in order]
    merged_records = _normalize_records_format(merged_records)
    return json.dumps(merged_records, ensure_ascii=False)


def _choose_model(engine: str, context_len: int) -> str:
    """Return the concrete model name for the current engine/config.

    - Encoded configs and local providers use the exact model configured by the user.
    - Legacy Kimi keeps the old context-length adaptive behavior.
    """
    config = model_kwargs_from_engine(engine)
    actual_model = str(config.get("model") or "").strip()
    provider = normalize_provider_name(config.get("provider") or engine, config.get("provider_type", ""))

    if provider == "kimi":
        if context_len < 5000:
            actual_model = "moonshot-v1-8k"
        elif context_len < 18000:
            actual_model = "moonshot-v1-32k"
        else:
            actual_model = "moonshot-v1-128k"

    if not actual_model:
        raise RuntimeError("No model name configured.")
    return actual_model


def _extract_field_names(user_requirement: str) -> List[str]:
    text = str(user_requirement or "").strip()
    candidates = re.findall(r"[A-Za-z0-9\u4e00-\u9fff/_\-]{1,30}", text)
    noise = {"请", "根据", "提取", "文档", "核心", "关键信息", "输出", "合法", "json", "字段", "模板", "表头"}
    fields: List[str] = []
    for token in candidates:
        if token in noise:
            continue
        if token not in fields:
            fields.append(token)
    return fields[:20]


def _build_rule_prefill_record(chunk_text: str, user_requirement: str) -> Dict[str, Any]:
    lib = _RULE_LIBRARY
    fields = _extract_field_names(user_requirement)
    # Reuse the compiled library across chunks. Nearby extraction keeps its historical
    # window-boundary semantics; category extraction performs one whole-chunk scan.
    nearby = find_nearby_value_candidates(chunk_text, fields, window=RULE_WINDOW, library=lib)
    categories = lib.extract_unique_values(chunk_text)

    record: Dict[str, Any] = {}
    field_hits = 0
    for field in fields:
        values = nearby.get(field, [])
        if values:
            record[field] = values[0]
            field_hits += 1

    if field_hits < RULE_MIN_FIELD_HITS:
        # generic fallback candidates for weakly structured tasks
        for category in ("date", "datetime", "time", "money", "quantity", "percentage", "number", "entity_like"):
            values = categories.get(category, [])
            if values and category not in record:
                record[category] = values[0]

    return {k: _normalize_text_value(v) for k, v in record.items() if _normalize_text_value(v)}


def _should_skip_llm(rule_record: Dict[str, Any], chunk_text: str, user_requirement: str) -> bool:
    # 通用模式下默认不因规则命中而跳过 LLM，避免多记录文本被提前截断。
    if not RULE_ALLOW_SKIP_LLM:
        return False

    if not rule_record:
        return False
    requested_fields = _extract_field_names(user_requirement)
    hits = sum(1 for f in requested_fields if _normalize_text_value(rule_record.get(f, "")))
    # skip LLM only when rule extraction already gives a reasonably structured hit
    if requested_fields and hits >= max(2, min(4, len(requested_fields) // 2)):
        return True
    if len(rule_record) >= 4 and len(chunk_text) < 900:
        return True
    return False


def _extract_one_chunk(chunk_text: str, user_requirement: str, engine: str) -> str:
    rule_record = _build_rule_prefill_record(chunk_text, user_requirement)
    if _should_skip_llm(rule_record, chunk_text, user_requirement):
        return json.dumps([rule_record], ensure_ascii=False)

    client, config = build_openai_client(engine)
    actual_model = str(config.get("model") or "").strip() or _choose_model(engine, len(chunk_text))

    prefill = json.dumps(rule_record, ensure_ascii=False) if rule_record else "{}"

    system_prompt = f"""
你是结构化信息抽取助手。

抽取规则：
1. 只基于给定上下文提取，不要编造。
2. 尽量完整抽取，不要遗漏多条记录中的后半部分。
3. 如果上下文中有多条对象/多行信息，必须优先输出 JSON 数组。
4. 每个对象代表一条独立记录，不要把多条记录合并成一条。
5. 不要把一个对象的值填到另一个对象。
6. 字段名尽量贴近用户要求；缺失字段填空字符串。
7. 只输出合法 JSON，不要输出解释、Markdown、代码块。
8. 下面给你一份本地规则预抽取结果，可作为候选参考，但不要盲信，必须以原文为准。

用户要求：
{user_requirement}

本地规则候选：
{prefill}

上下文：
{chunk_text}
""".strip()

    with client, model_request_errors():
        ensure_parse_active()
        response = client.chat.completions.create(
            model=actual_model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "请直接输出合法 JSON。"},
            ],
            temperature=0.0,
            max_tokens=PARA_MAX_OUTPUT_TOKENS,
        )

    raw_content = redact_model_text(response.choices[0].message.content.strip(), config)
    if raw_content.startswith("```json"):
        raw_content = raw_content[7:]
    if raw_content.startswith("```"):
        raw_content = raw_content[3:]
    if raw_content.endswith("```"):
        raw_content = raw_content[:-3]
    return raw_content.strip()


def _run_chunk(deadline, stopped, *args):
    with chunk_budget(deadline, stopped):
        return _extract_one_chunk(*args)


def analyze_document(file_path, engine="DeepSeek", user_requirement="请提取文档的核心关键信息"):
    print(f"1. Reading file: {file_path}")
    document_text = extract_all_text(file_path)
    if document_text.startswith(READ_ERROR):
        raise RuntimeError(document_text)

    document_text = require_document_text(_clean_text(document_text))
    char_count = len(document_text)
    print(f"   Characters read: {char_count}")

    print("2. Splitting the document into chunks...")
    if PARA_USE_PROCESS_POOL:
        try:
            with ProcessPoolExecutor(max_workers=max(1, PARA_CPU_WORKERS)) as pool:
                future = pool.submit(_prepare_chunks, document_text)
                chunks = future.result()
        except Exception as e:
            print(f"Warning: Parallel preprocessing failed ({e}). Using a single process.")
            chunks = _prepare_chunks(document_text)
    else:
        chunks = _prepare_chunks(document_text)

    if not chunks:
        chunks = [document_text]

    print(f"3. Chunks prepared: {len(chunks)}")
    for i, chunk in enumerate(chunks, 1):
        print(f"   - Chunk {i}: {len(chunk)} characters")

    print(f"4. Processing model requests (workers={PARA_REQUEST_WORKERS})...")
    # Start at most one chunk per worker. Queue time must not consume another chunk's deadline.
    chunk_timeout = model_request_timeout() + 5
    executor = ThreadPoolExecutor(max_workers=PARA_REQUEST_WORKERS)
    ordered_results: Dict[int, str] = {}
    chunk_errors: Dict[int, str] = {}
    pending = {}
    next_chunk = 0
    stopped = threading.Event()
    try:
        while next_chunk < len(chunks) or pending:
            while next_chunk < len(chunks) and len(pending) < PARA_REQUEST_WORKERS:
                ensure_parse_active()
                deadline = monotonic() + chunk_timeout
                future = executor.submit(copy_context().run, _run_chunk, deadline, stopped,
                                         chunks[next_chunk], user_requirement, engine)
                pending[future] = (next_chunk, deadline)
                next_chunk += 1
            oldest = next(iter(pending))
            first_deadline = pending[oldest][1]
            ready, _ = wait(pending, timeout=max(0, first_deadline - monotonic()), return_when=FIRST_COMPLETED)
            ensure_parse_active()
            if monotonic() >= first_deadline:
                ready.add(oldest)
            for future in ready:
                idx, deadline = pending.pop(future)
                try:
                    ordered_results[idx] = future.result(timeout=max(0, deadline - monotonic()))
                except TimeoutError:
                    raise TimeoutError(f"Model request timed out for chunk {idx + 1}.") from None
                except ModelRequestError:
                    # A spent retry budget cannot be bypassed via a fallback
                    # parser, or silently turn a missing chunk into success.
                    raise
                except Exception as exc:
                    chunk_errors[idx] = type(exc).__name__
                    print(f"Warning: Extraction failed for chunk {idx + 1}: {type(exc).__name__}")
    except (TimeoutError, ModelRequestError):
        stopped.set()
        raise
    finally:
        # Any in-flight SDK call keeps its own global permit until it exits.
        executor.shutdown(wait=not stopped.is_set(), cancel_futures=True)
    raw_json_texts = [ordered_results[idx] for idx in sorted(ordered_results)]

    if not raw_json_texts:
        if chunk_errors:
            raise RuntimeError("The primary parser failed on all chunks: " + " | ".join(
                f"chunk{idx + 1}={msg}" for idx, msg in sorted(chunk_errors.items())
            ))
        raise RuntimeError("The primary parser returned no results. Trying the LangChain fallback.")

    print("5. Merging and normalizing results locally...")
    merged_result = _merge_json_texts_locally(raw_json_texts)
    parsed_result = _safe_parse_json(merged_result)

    if parsed_result is None:
        raise RuntimeError("The primary parser returned invalid JSON. Trying the LangChain fallback.")

    records = _flatten_records(parsed_result)
    if isinstance(parsed_result, list) and len(records) == 0:
        raise RuntimeError("The primary parser returned an empty array. Trying the LangChain fallback.")
    if isinstance(parsed_result, dict) and not parsed_result:
        raise RuntimeError("The primary parser returned an empty object. Trying the LangChain fallback.")

    return merged_result
