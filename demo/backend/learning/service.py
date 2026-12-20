# -*- coding: utf-8 -*-
"""A23 系统学习中心 V2：标准样本 + 自动证据对齐 + 人工复核。

兼容 V1 的全部公共接口，并新增：
1. 将标准表格的每个非空字段自动回查到标准原文；
2. 对证据给出 high / medium / low 三档可信度；
3. high 自动接受，medium / low 进入人工复核队列；
4. 只有 verified + enabled + evidence_review_complete 的样本参与 Few-shot；
5. Few-shot 优先使用“标准结果对应原文证据”，不再只截取原文开头。

本模块只处理 learning_data，不修改原 ParseTask / test_files / 导出 / 定位数据。
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import ExitStack, closing
from tempfile import NamedTemporaryFile
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable
import copy
import csv
import hashlib
import html
import json
import re
import shutil
import threading
import time
import uuid

from backend.parser import DocumentReadError, WordLayout, read_docx_file, read_text_file
from backend.excel_layout import selected_sheets, source_value
from backend.file_storage import directory_ok

try:
    import openpyxl
except Exception:  # pragma: no cover
    openpyxl = None

try:
    import docx
except Exception:  # pragma: no cover
    docx = None


DEFAULT_SETTINGS = {
    "enabled": False,
    "top_k": 3,
    "verified_only": True,
    "min_score": 0.035,
    "max_prompt_chars": 10000,
    "require_evidence_review": True,
}


class LearningError(RuntimeError):
    pass


def _checked(path: Path) -> Path:
    from fastapi import HTTPException
    from backend.file_storage import anchored_path
    try:
        return anchored_path(path.parent, path.name)
    except (HTTPException, OSError):
        raise LearningError("Invalid file path.") from None


def _json_dump(path: Path, data: Any) -> None:
    path = _checked(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _safe_name(name: str) -> str:
    name = str(name or "").strip().replace("\\", "_").replace("/", "_")
    name = re.sub(r"[\x00-\x1f:*?\"<>|]", "_", name)
    return name[:180] or "sample_file"


def _norm_text(value: Any) -> str:
    text = str(value if value is not None else "").lower()
    text = text.replace("，", ",").replace("：", ":").replace("；", ";")
    text = re.sub(r"\s+", "", text)
    return re.sub(r"[^0-9a-z\u4e00-\u9fff.%+\-]", "", text)


def _norm_loose(value: Any) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", str(value if value is not None else "").lower())


def _tokens(text: str, limit: int = 30000) -> set[str]:
    raw = str(text or "")[:limit].lower()
    words = set(re.findall(r"[a-z][a-z0-9_\-]{1,30}|\d+(?:\.\d+)?%?", raw))
    chinese = re.sub(r"[^\u4e00-\u9fff]", "", raw)
    if len(chinese) == 1:
        words.add(chinese)
    else:
        words.update(chinese[i:i + 2] for i in range(max(0, len(chinese) - 1)))
    return {t for t in words if t}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / max(1, len(a | b))


def _file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _cell_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _read_text_file(path: Path) -> str:
    try:
        return read_text_file(path)
    except DocumentReadError as exc:
        raise LearningError(str(exc)) from exc


_MAX_CELLS = 1_000_000
_LARGE = "The reference table exceeds the safety limit."


def _bounded_rows(sheet, remaining):
    if (sheet.max_row or 1) * (sheet.max_column or 1) > remaining[0]:
        raise LearningError(_LARGE)
    for row in sheet.iter_rows():
        remaining[0] -= max(len(row), 1)
        if remaining[0] < 0:
            raise LearningError(_LARGE)
        yield tuple(source_value(cell) for cell in row)


def extract_source_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in {".txt", ".md", ".json", ".py", ".csv"}:
        return _read_text_file(path)
    if ext in {".html", ".htm"}:
        raw = _read_text_file(path)
        raw = re.sub(r"<script\b[^>]*>.*?</script>", " ", raw, flags=re.I | re.S)
        raw = re.sub(r"<style\b[^>]*>.*?</style>", " ", raw, flags=re.I | re.S)
        raw = re.sub(r"<[^>]+>", "\n", raw)
        return html.unescape(raw)
    if ext == ".docx":
        if docx is None:
            raise LearningError("Reading a reference DOCX document requires python-docx.")
        try:
            return read_docx_file(path)
        except DocumentReadError as exc:
            raise LearningError(str(exc)) from exc
    if ext == ".xlsx":
        if openpyxl is None:
            raise LearningError("Reading a reference XLSX document requires openpyxl.")
        parts: list[str] = []
        with path.open("rb") as stream, closing(openpyxl.load_workbook(stream, data_only=True, read_only=True)) as wb:
            remaining = [_MAX_CELLS]
            try:
                sheets = selected_sheets(wb, diagnose=False)
            except DocumentReadError as exc:
                raise LearningError(str(exc)) from exc
            for ws in sheets:
                parts.append(f"[Sheet] {ws.title}")
                for row in _bounded_rows(ws, remaining):
                    values = [_cell_text(v) for v in row]
                    if any(values):
                        parts.append(" | ".join(values))
        return "\n".join(parts)
    if ext == ".pdf":
        try:
            import pdfplumber
        except Exception as exc:
            raise LearningError("Reading a reference PDF requires pdfplumber.") from exc
        parts: list[str] = []
        with pdfplumber.open(str(path)) as pdf:
            for i, page in enumerate(pdf.pages):
                text = page.extract_text() or ""
                if text.strip():
                    parts.append(f"[Page {i + 1}]\n{text}")
        return "\n".join(parts)
    raise LearningError(f"Unsupported reference document format: {ext or 'unknown'}")


def build_source_blocks(source_text: str, max_blocks: int = 5000) -> list[dict[str, Any]]:
    """把标准原文切成稳定的证据候选块；保留原文本，不做事实改写。"""
    source = str(source_text or "")
    blocks: list[dict[str, Any]] = []
    pos = 0
    seq = 0
    for raw_line in source.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        line_start = pos
        pos += len(raw_line)
        stripped = line.strip()
        if not stripped:
            continue
        lead = len(line) - len(line.lstrip())
        start = line_start + lead
        # 长行按中文句号等标点切分，避免证据块过长；短行直接作为一块。
        pieces = [stripped]
        if len(stripped) > 260:
            pieces = [p.strip() for p in re.split(r"(?<=[。！？!?；;])", stripped) if p.strip()]
        cursor = 0
        for piece in pieces:
            local = stripped.find(piece, cursor)
            if local < 0:
                local = cursor
            bstart = start + local
            bend = bstart + len(piece)
            cursor = local + len(piece)
            seq += 1
            blocks.append({
                "block_id": f"b{seq}",
                "text": piece,
                "start": bstart,
                "end": bend,
            })
            if len(blocks) >= max_blocks:
                return blocks
    if not blocks and source.strip():
        t = source.strip()
        start = source.find(t)
        blocks.append({"block_id": "b1", "text": t, "start": max(0, start), "end": max(0, start) + len(t)})
    return blocks


def _detect_header_row(matrix: list[list[str]]) -> int:
    best_idx = 0
    best_score = -1
    for idx, row in enumerate(matrix[:20]):
        non_empty = [v for v in row if str(v).strip()]
        if not non_empty:
            continue
        text_cells = sum(1 for v in non_empty if not re.fullmatch(r"[-+]?\d[\d,.]*%?", str(v).strip()))
        unique = len(set(non_empty))
        score = len(non_empty) * 4 + text_cells * 3 + unique
        if len(non_empty) >= 2 and score > best_score:
            best_idx, best_score = idx, score
    return best_idx


def _matrix_to_rows(matrix: list[list[str]]) -> dict[str, Any]:
    matrix = [[_cell_text(v) for v in row] for row in matrix]
    matrix = [row for row in matrix if any(str(v).strip() for v in row)]
    if not matrix:
        raise LearningError("The reference table is empty.")
    header_idx = _detect_header_row(matrix)
    raw_headers = matrix[header_idx]
    last = max((i for i, v in enumerate(raw_headers) if str(v).strip()), default=-1)
    if last < 0:
        raise LearningError("No header found in the reference table.")
    headers: list[str] = []
    used: dict[str, int] = {}
    for i, value in enumerate(raw_headers[:last + 1]):
        base = str(value or "").strip() or f"Column {i + 1}"
        used[base] = used.get(base, 0) + 1
        headers.append(base if used[base] == 1 else f"{base}_{used[base]}")
    rows: list[dict[str, str]] = []
    if len(headers) * (len(matrix) - header_idx - 1) > _MAX_CELLS:
        raise LearningError(_LARGE)
    for raw in matrix[header_idx + 1:]:
        vals = list(raw[:len(headers)]) + [""] * max(0, len(headers) - len(raw))
        if not any(str(v).strip() for v in vals):
            continue
        rows.append({headers[i]: _cell_text(vals[i]) for i in range(len(headers))})
    if not rows:
        raise LearningError("The reference table has headers but no data rows.")
    return {"columns": headers, "rows": rows, "header_row_index": header_idx}


def extract_target_table(path: Path) -> dict[str, Any]:
    ext = path.suffix.lower()
    if ext == ".xlsx":
        if openpyxl is None:
            raise LearningError("Reading reference results in XLSX format requires openpyxl.")
        with path.open("rb") as stream, closing(openpyxl.load_workbook(stream, data_only=True, read_only=True)) as wb:
            best: tuple[int, str, list[list[str]]] | None = None
            remaining = [_MAX_CELLS]
            for ws in wb.worksheets:
                if ws.sheet_state != "visible":
                    continue
                matrix = [[_cell_text(v) for v in row] for row in _bounded_rows(ws, remaining)]
                non_empty = sum(1 for row in matrix for v in row if str(v).strip())
                if best is None or non_empty > best[0]:
                    best = (non_empty, ws.title, matrix)
            if not best or best[0] <= 0:
                raise LearningError("The reference workbook is empty.")
            payload = _matrix_to_rows(best[2])
            payload["sheet_name"] = best[1]
            return payload
    if ext == ".csv":
        matrix = []
        remaining = _MAX_CELLS
        for row in csv.reader(_read_text_file(path).splitlines()):
            remaining -= max(len(row), 1)
            if remaining < 0:
                raise LearningError(_LARGE)
            matrix.append(row)
        return _matrix_to_rows(matrix)
    if ext == ".docx":
        if docx is None:
            raise LearningError("Reading reference results in DOCX format requires python-docx.")
        with path.open("rb") as stream:
            d = docx.Document(stream)
        try:
            layout = WordLayout(d)
            if not d.tables:
                raise LearningError("No table found in the reference DOCX file.")
            best_table = max(d.tables, key=lambda t: len(t.rows) * (len(t.columns) if t.rows else 0))
            if len(best_table.rows) * len(best_table.columns) > _MAX_CELLS:
                raise LearningError(_LARGE)
            return _matrix_to_rows(list(layout.logical_rows(best_table)))
        except DocumentReadError as exc:
            raise LearningError(str(exc)) from exc
    if ext == ".json":
        from backend.api_security import JsonDepth
        try:
            text = _read_text_file(path)
            JsonDepth().feed(text.encode())
            data = json.loads(text)
        except (ValueError, RecursionError):
            raise LearningError("Invalid or excessively nested JSON.") from None
        rows = data.get("rows") if isinstance(data, dict) else data
        fields = (data.get("columns") or []) if isinstance(data, dict) else []
        if (not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows)
                or not isinstance(fields, list) or any(isinstance(c, (dict, list)) for c in fields)):
            raise LearningError("Reference JSON must contain a rows array or be an array of objects.")
        columns = [str(c) for c in fields] or list(dict.fromkeys(k for row in rows for k in row))
        if len(rows) * max(1, len(columns)) > _MAX_CELLS:
            raise LearningError(_LARGE)
        return {"columns": columns, "rows": [{c: _cell_text(r.get(c, "")) for c in columns} for r in rows]}
    raise LearningError(f"Unsupported reference results format: {ext or 'unknown'}")


def _number_variants(value: str) -> list[str]:
    value = str(value or "").strip()
    if not value:
        return []
    out = [value]
    compact = value.replace("，", ",").replace(" ", "")
    if re.fullmatch(r"[-+]?\d[\d,]*(?:\.\d+)?%?", compact):
        no_comma = compact.replace(",", "")
        out.append(no_comma)
        try:
            suffix = "%" if no_comma.endswith("%") else ""
            num = no_comma[:-1] if suffix else no_comma
            f = float(num)
            if f.is_integer():
                out.append(str(int(f)) + suffix)
            else:
                out.append((f"{f:.10f}".rstrip("0").rstrip(".")) + suffix)
            if not suffix:
                out.extend([f"{f:,.2f}", f"{f:,.1f}", f"{f:,g}"])
        except Exception:
            pass
    return list(dict.fromkeys(v for v in out if v))


def _to_number(value: str) -> float | None:
    text = str(value or "").strip().replace("，", ",").replace(",", "")
    text = text.rstrip("%")
    if not re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text):
        return None
    try:
        return float(text)
    except Exception:
        return None


def _field_unit(field: str) -> str:
    f = str(field or "")
    m = re.search(r"[（(]\s*([^()（）]{1,12})\s*[）)]", f)
    return (m.group(1).strip() if m else "")


def _convert_number_to_target_unit(number: float, source_unit: str, target_unit: str) -> float | None:
    su = str(source_unit or "").replace(" ", "")
    tu = str(target_unit or "").replace(" ", "")
    if not su or not tu:
        return None
    if su == tu:
        return number
    # 金额换算，目标最常见为亿元/万元/元。
    amount_to_yuan = {"元": 1.0, "万元": 1e4, "亿元": 1e8, "万亿元": 1e12}
    if su in amount_to_yuan and tu in amount_to_yuan:
        return number * amount_to_yuan[su] / amount_to_yuan[tu]
    # 人口/数量常见单位。
    people_to_person = {"人": 1.0, "万人": 1e4, "亿人": 1e8, "万": 1e4, "亿": 1e8}
    target_people = {"人": 1.0, "万人": 1e4, "万": 1e4, "亿人": 1e8, "亿": 1e8}
    if su in people_to_person and tu in target_people:
        return number * people_to_person[su] / target_people[tu]
    if su == "%" and tu in {"%", "百分比"}:
        return number
    return None


def _numeric_candidates(text: str) -> list[tuple[float, str, str]]:
    """返回 (数值, 原始数字串, 紧随单位)。"""
    out: list[tuple[float, str, str]] = []
    pattern = re.compile(r"(?<![\d.])([-+]?\d[\d,，]*(?:\.\d+)?)\s*(万亿元|亿元|万元|亿人|万人|%|元|人|万|亿)?")
    for m in pattern.finditer(str(text or "")):
        raw = m.group(1)
        num = _to_number(raw)
        if num is None:
            continue
        out.append((num, raw, m.group(2) or ""))
    return out


def _field_keywords(field: str) -> list[str]:
    f = str(field or "").strip()
    base = re.sub(r"[（(][^()（）]*[）)]", "", f)
    kws = [f, base]
    aliases = {
        "gdp": ["gdp", "地区生产总值", "生产总值"],
        "生产总值": ["gdp", "地区生产总值", "生产总值"],
        "常住人口": ["常住人口", "人口"],
        "人均gdp": ["人均gdp", "人均地区生产总值", "人均生产总值"],
        "一般公共预算收入": ["一般公共预算收入", "财政收入"],
        "城市": ["城市", "地区", "地市"],
    }
    low = f.lower()
    for key, values in aliases.items():
        if key in low:
            kws.extend(values)
    return list(dict.fromkeys(k.strip() for k in kws if k and k.strip()))


def _field_context_score(
    field: str,
    block: str,
    block_loose: str | None = None,
    normalized_keywords: list[str] | None = None,
) -> float:
    nb = block_loose if block_loose is not None else _norm_loose(block)
    keywords = normalized_keywords
    if keywords is None:
        keywords = [_norm_loose(kw) for kw in _field_keywords(field)]
    best = 0.0
    for nk in keywords:
        if nk and nk in nb:
            best = max(best, 1.0 if len(nk) >= 3 else 0.75)
    return best


def _prepare_value_context(value: str, field: str) -> dict[str, Any]:
    value_text = _cell_text(value)
    variants = _number_variants(value_text)
    return {
        "value": value_text,
        "variants": [(variant, _norm_text(variant)) for variant in variants],
        "norm": _norm_text(value_text),
        "loose": _norm_loose(value_text),
        "number": _to_number(value_text),
        "target_unit": _field_unit(field),
        "field_keywords": [_norm_loose(kw) for kw in _field_keywords(field)],
    }


def _value_score(
    value: str,
    field: str,
    block: str,
    *,
    block_norm: str | None = None,
    block_lower: str | None = None,
    block_loose: str | None = None,
    block_numeric: list[tuple[float, str, str]] | None = None,
    value_context: dict[str, Any] | None = None,
) -> tuple[float, str, str]:
    """返回 score, match_type, matched_text。支持复用预计算文本特征。"""
    ctx = value_context or _prepare_value_context(value, field)
    value_text = str(ctx.get("value") or "")
    if not value_text:
        return 0.0, "empty", ""
    block_text = str(block or "")
    nv = str(ctx.get("norm") or "")
    nb = block_norm if block_norm is not None else _norm_text(block_text)
    lower_block = block_lower if block_lower is not None else block_text.lower()

    # 文本/数字直接命中：最高等级。
    for variant, nvar in ctx.get("variants") or []:
        if variant and str(variant).lower() in lower_block:
            return 1.0, "exact", str(variant)
        if nvar and nvar in nb:
            return 0.97, "normalized_exact", str(variant)
    if nv and len(nv) >= 2 and nv in nb:
        return 0.96, "normalized_exact", value_text

    target_num = ctx.get("number")
    if target_num is not None:
        target_unit = str(ctx.get("target_unit") or "")
        best = (0.0, "numeric_unmatched", "")
        numeric_candidates = block_numeric if block_numeric is not None else _numeric_candidates(block_text)
        for source_num, raw, source_unit in numeric_candidates:
            denom = max(1.0, abs(target_num))
            rel = abs(source_num - target_num) / denom
            if rel <= 1e-10:
                cand = (0.95, "numeric_exact", raw + source_unit)
            else:
                converted = _convert_number_to_target_unit(source_num, source_unit, target_unit)
                if converted is None:
                    continue
                rel2 = abs(converted - target_num) / denom
                if rel2 <= 1e-10:
                    cand = (0.91, "unit_conversion", raw + source_unit)
                elif rel2 <= 0.0005:
                    cand = (0.82, "unit_conversion_rounded", raw + source_unit)
                elif rel2 <= 0.005:
                    cand = (0.76, "unit_conversion_approx", raw + source_unit)
                elif rel2 <= 0.02:
                    cand = (0.68, "unit_conversion_approx", raw + source_unit)
                else:
                    continue
            if cand[0] > best[0]:
                best = cand
        if best[0] > 0:
            return best

    # 字符串近似命中只作为待核对证据，不自动通过。
    loose_v = str(ctx.get("loose") or "")
    loose_b = block_loose if block_loose is not None else _norm_loose(block_text)
    if loose_v and loose_b and len(loose_v) >= 2:
        if len(loose_v) <= 40:
            matcher = SequenceMatcher(None, loose_v, loose_b)
            # quick_ratio/real_quick_ratio are upper bounds for ratio(); skipping
            # below-threshold candidates is exact, not heuristic.
            if matcher.real_quick_ratio() < 0.60 or matcher.quick_ratio() < 0.60:
                return 0.0, "unmatched", ""
            ratio = matcher.ratio()
            if ratio >= 0.60:
                return min(0.74, 0.45 + ratio * 0.35), "fuzzy", ""
    return 0.0, "unmatched", ""


def _candidate_score(
    value: str,
    field: str,
    block: dict[str, Any],
    row: dict[str, Any],
    *,
    prepared_block: dict[str, Any] | None = None,
    row_norm_values: dict[str, str] | None = None,
    row_present_fields: set[str] | None = None,
    row_non_empty_count: int | None = None,
    value_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    text = str(block.get("text") or "")
    pb = prepared_block or {}
    block_norm = pb.get("norm") if pb else None
    block_loose = pb.get("loose") if pb else None
    vscore, match_type, matched_text = _value_score(
        value,
        field,
        text,
        block_norm=block_norm,
        block_lower=pb.get("lower") if pb else None,
        block_loose=block_loose,
        block_numeric=pb.get("numeric") if pb else None,
        value_context=value_context,
    )
    fscore = _field_context_score(
        field,
        text,
        block_loose=block_loose,
        normalized_keywords=(value_context or {}).get("field_keywords"),
    )

    if row_present_fields is not None and row_non_empty_count is not None:
        other_total = max(0, row_non_empty_count - (1 if _cell_text((row or {}).get(field, "")) else 0))
        other_hits = len(row_present_fields) - (1 if str(field) in row_present_fields else 0)
    else:
        other_hits = 0
        other_total = 0
        normalized_text = block_norm if block_norm is not None else _norm_text(text)
        for k, v in (row or {}).items():
            if str(k) == str(field):
                continue
            vv = _cell_text(v)
            if not vv:
                continue
            other_total += 1
            nvv = (row_norm_values or {}).get(str(k)) if row_norm_values is not None else None
            if nvv is None:
                nvv = _norm_text(vv)
            if nvv and nvv in normalized_text:
                other_hits += 1
    row_score = other_hits / max(1, min(3, other_total)) if other_total else 0.0
    if vscore <= 0:
        score = 0.16 * fscore + 0.08 * row_score
    else:
        score = vscore * 0.82 + fscore * 0.12 + min(1.0, row_score) * 0.06
    return {
        "block_id": block.get("block_id", ""),
        "source_start": block.get("start", -1),
        "source_end": block.get("end", -1),
        "source_text": text,
        "score": round(min(1.0, score), 4),
        "match_type": match_type,
        "matched_text": matched_text,
        "field_context": round(fscore, 4),
        "row_context": round(row_score, 4),
    }


def _confidence_for(best: dict[str, Any] | None, second: dict[str, Any] | None) -> tuple[str, float, str]:
    if not best:
        return "low", 0.0, "No supporting source evidence found"
    score = float(best.get("score") or 0)
    second_score = float((second or {}).get("score") or 0)
    margin = score - second_score
    match_type = str(best.get("match_type") or "")
    # 只有强值命中且具有足够唯一性，才自动作为高可信。
    if score >= 0.86 and match_type in {"exact", "normalized_exact", "numeric_exact", "unit_conversion"} and margin >= 0.08:
        return "high", score, "The value has a distinctive match"
    if score >= 0.62:
        if match_type.startswith("unit_conversion"):
            return "medium", score, "Check the unit conversion or approximate value manually"
        if margin < 0.08:
            return "medium", score, "Multiple similar matches require confirmation"
        return "medium", score, "Likely match, below the automatic acceptance threshold"
    return "low", score, "No reliable match. Enter an excerpt manually."


def build_provenance(source_text: str, target: dict[str, Any], max_items: int = 1200) -> list[dict[str, Any]]:
    blocks = build_source_blocks(source_text)
    # Normalization and numeric tokenization used to run once per field per block.
    # Precompute block features once; scoring semantics remain unchanged.
    prepared_blocks = [
        {
            "norm": _norm_text(str(block.get("text") or "")),
            "loose": _norm_loose(str(block.get("text") or "")),
            "lower": str(block.get("text") or "").lower(),
            "numeric": _numeric_candidates(str(block.get("text") or "")),
        }
        for block in blocks
    ]

    evidence: list[dict[str, Any]] = []
    columns = target.get("columns") or []
    for row_idx, row in enumerate(target.get("rows") or []):
        if not isinstance(row, dict):
            continue
        row_norm_values = {str(k): _norm_text(_cell_text(v)) for k, v in row.items() if _cell_text(v)}
        row_non_empty_count = len(row_norm_values)
        row_present_by_block = [
            {key for key, norm_value in row_norm_values.items() if norm_value and norm_value in prepared["norm"]}
            for prepared in prepared_blocks
        ]
        for field in columns or row.keys():
            value = _cell_text(row.get(field, ""))
            if not value:
                continue
            field_text = str(field)
            value_context = _prepare_value_context(value, field_text)
            candidates = [
                _candidate_score(
                    value,
                    field_text,
                    block,
                    row,
                    prepared_block=prepared_blocks[idx],
                    row_norm_values=row_norm_values,
                    row_present_fields=row_present_by_block[idx],
                    row_non_empty_count=row_non_empty_count,
                    value_context=value_context,
                )
                for idx, block in enumerate(blocks)
            ]
            candidates.sort(key=lambda x: float(x.get("score") or 0), reverse=True)
            top = [c for c in candidates[:3] if float(c.get("score") or 0) > 0]
            best = top[0] if top else None
            second = top[1] if len(top) > 1 else None
            confidence, score, reason = _confidence_for(best, second)
            item: dict[str, Any] = {
                "row_index": row_idx,
                "field": field_text,
                "value": value,
                "matched": bool(best and score >= 0.45),
                "confidence": confidence,
                "confidence_score": round(score, 4),
                "reason": reason,
                "match_type": str((best or {}).get("match_type") or "unmatched"),
                "matched_text": str((best or {}).get("matched_text") or ""),
                "source_block": str((best or {}).get("block_id") or ""),
                "source_start": int((best or {}).get("source_start", -1) if (best or {}).get("source_start", -1) is not None else -1),
                "source_end": int((best or {}).get("source_end", -1) if (best or {}).get("source_end", -1) is not None else -1),
                "source_text": str((best or {}).get("source_text") or ""),
                "candidates": top,
                "needs_review": confidence in {"medium", "low"},
                "review_status": "auto_accepted" if confidence == "high" else "pending",
                "review_note": "",
            }
            evidence.append(item)
            if len(evidence) >= max_items:
                return evidence
    return evidence


def _review_summary(provenance: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"high": 0, "medium": 0, "low": 0}
    pending = 0
    confirmed = 0
    for item in provenance or []:
        level = str(item.get("confidence") or "low")
        counts[level if level in counts else "low"] += 1
        rs = str(item.get("review_status") or "")
        if item.get("needs_review") and rs not in {"confirmed", "manual_confirmed"}:
            pending += 1
        if rs in {"confirmed", "manual_confirmed", "auto_accepted"}:
            confirmed += 1
    return {
        "high": counts["high"],
        "medium": counts["medium"],
        "low": counts["low"],
        "total": sum(counts.values()),
        "pending_count": pending,
        "confirmed_count": confirmed,
        "complete": bool(provenance) and pending == 0 and confirmed == len(provenance),
    }


def _approved_for_prompt(sample: dict) -> bool:
    review = sample.get("review") or {}
    return bool(sample.get("enabled") and sample.get("status") == "verified"
                and review.get("complete") and review.get("completed_at"))


def _dedup_evidence_text(provenance: list[dict[str, Any]], row_indexes: set[int] | None = None, max_chars: int = 4000) -> str:
    seen: set[str] = set()
    chunks: list[str] = []
    total = 0
    for item in provenance or []:
        if row_indexes is not None and int(item.get("row_index", -1)) not in row_indexes:
            continue
        if str(item.get("review_status") or "") not in {"auto_accepted", "confirmed", "manual_confirmed"}:
            continue
        text = str(item.get("source_text") or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        if total + len(text) + 2 > max_chars:
            break
        chunks.append(text)
        total += len(text) + 1
    return "\n".join(chunks)


@dataclass
class Match:
    sample: dict[str, Any]
    score: float


class LearningService:
    def __init__(self, project_root: Path | str):
        self.project_root = Path(project_root).resolve()
        self.root = self.project_root / "learning_data"
        self.originals = self.root / "originals"
        self.targets = self.root / "targets"
        self.samples_dir = self.root / "samples"
        self.settings_path = self.root / "settings.json"
        self._lock = threading.RLock()
        self._settings_cache: tuple[tuple[int, int] | None, dict[str, Any]] | None = None
        self._sample_cache: dict[Path, tuple[tuple[int, int], dict[str, Any]]] = {}
        self._sample_versions: dict[str, tuple[int, int]] = {}
        self._match_feature_cache: dict[str, tuple[tuple[int, int] | None, set[str], set[str]]] = {}
        for p in (self.root, self.originals, self.targets, self.samples_dir):
            if not directory_ok(p):
                raise LearningError("Invalid file path.")
            p.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _path_stamp(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
            return (stat.st_mtime_ns, stat.st_size)
        except OSError:
            return None

    @staticmethod
    def _normalize_settings(data: dict[str, Any]) -> dict[str, Any]:
        data = dict(data or {})
        data["enabled"] = bool(data.get("enabled"))
        data["verified_only"] = bool(data.get("verified_only", True))
        data["require_evidence_review"] = bool(data.get("require_evidence_review", True))
        data["top_k"] = max(1, min(5, int(data.get("top_k") or 3)))
        data["min_score"] = max(0.0, min(1.0, float(data.get("min_score") or 0.035)))
        data["max_prompt_chars"] = max(3000, min(30000, int(data.get("max_prompt_chars") or 10000)))
        return data

    def settings(self) -> dict[str, Any]:
        stamp = self._path_stamp(_checked(self.settings_path))
        with self._lock:
            if self._settings_cache is not None and self._settings_cache[0] == stamp:
                return dict(self._settings_cache[1])

            data = dict(DEFAULT_SETTINGS)
            if stamp is not None:
                try:
                    stored = json.loads(self.settings_path.read_text(encoding="utf-8"))
                    if isinstance(stored, dict):
                        data.update({k: v for k, v in stored.items() if k in DEFAULT_SETTINGS})
                except Exception:
                    pass
            data = self._normalize_settings(data)
            self._settings_cache = (stamp, dict(data))
            return data

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self.settings()
            for key in ("enabled", "verified_only", "top_k", "min_score", "max_prompt_chars", "require_evidence_review"):
                if key in patch:
                    data[key] = patch[key]
            data = self._normalize_settings(data)
            _json_dump(self.settings_path, data)
            self._settings_cache = (self._path_stamp(self.settings_path), dict(data))
            return data

    def _sample_path(self, sample_id: str) -> Path:
        sid = str(sample_id or "")
        if not re.fullmatch(r"[0-9a-zA-Z_-]{1,128}", sid):
            raise LearningError("Invalid sample_id.")
        return _checked(self.samples_dir / f"{sid}.json")

    def _upgrade_sample(self, item: dict[str, Any], *, save: bool = False) -> dict[str, Any]:
        changed = False
        provenance = item.get("provenance")
        if not isinstance(provenance, list) or (provenance and "confidence" not in provenance[0]):
            source_text = str((item.get("source") or {}).get("text") or "")
            target = item.get("target") or {}
            item["provenance"] = build_provenance(source_text, target)
            provenance = item["provenance"]
            changed = True
        summary = _review_summary(provenance or [])
        review = dict(item.get("review") or {})
        if review.get("pending_count") != summary["pending_count"] or review.get("complete") != summary["complete"]:
            review.update(summary)
            changed = True
        review.setdefault("policy", "high_auto_medium_low_manual")
        if item.get("status") == "verified" and not review.get("completed_at") and "requested_status" in item:
            # Earlier releases could auto-promote on creation. Only a candidate promoted later
            # has unambiguous evidence of an explicit status change in those records.
            if item["requested_status"] == "candidate" and summary["complete"] and item.get("updated_at"):
                review["completed_at"] = item["updated_at"]
            else:
                item["status"] = "candidate"
            changed = True
        item["review"] = review
        quality = dict(item.get("quality") or {})
        quality.update({
            "evidence_count": summary["total"],
            "matched_count": sum(1 for x in provenance or [] if x.get("matched")),
            "match_rate": round(sum(1 for x in provenance or [] if x.get("matched")) / max(1, summary["total"]), 4),
            "high_count": summary["high"],
            "medium_count": summary["medium"],
            "low_count": summary["low"],
            "pending_review_count": summary["pending_count"],
        })
        item["quality"] = quality
        if save and changed and item.get("sample_id"):
            _json_dump(self._sample_path(str(item["sample_id"])), item)
        return item

    def _load_sample_file(self, path: Path) -> dict[str, Any] | None:
        try:
            if self._sample_path(path.stem) != path:
                return None
        except LearningError:
            return None
        stamp = self._path_stamp(path)
        if stamp is None:
            self._sample_cache.pop(path, None)
            return None
        cached = self._sample_cache.get(path)
        if cached is not None and cached[0] == stamp:
            item = copy.deepcopy(cached[1])
        else:
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            if not isinstance(loaded, dict) or loaded.get("sample_id") != path.stem:
                return None
            item = self._upgrade_sample(loaded, save=True)
            # An upgrade may rewrite the file; cache the post-upgrade stamp.
            stamp = self._path_stamp(path) or stamp
            self._sample_cache[path] = (stamp, copy.deepcopy(item))
        sid = str(item.get("sample_id") or "")
        if sid:
            self._sample_versions[sid] = stamp
        return item

    def list_samples(self) -> list[dict[str, Any]]:
        with self._lock:
            rows: list[dict[str, Any]] = []
            paths = list(self.samples_dir.glob("*.json"))
            live_paths = set(paths)
            for stale in [p for p in self._sample_cache if p not in live_paths]:
                self._sample_cache.pop(stale, None)
            for path in paths:
                item = self._load_sample_file(path)
                if item is not None:
                    rows.append(item)
            rows.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
            return rows

    def get_sample(self, sample_id: str) -> dict[str, Any]:
        path = self._sample_path(sample_id)
        if not path.exists():
            raise LearningError("Reference sample not found.")
        with self._lock:
            data = self._load_sample_file(path)
            if not isinstance(data, dict):
                raise LearningError("The reference sample is damaged.")
            return data

    def create_sample_from_paths(
        self,
        source_path: Path,
        target_path: Path,
        *,
        source_name: str = "",
        target_name: str = "",
        sample_name: str = "",
        task_type: str = "",
        schema_name: str = "",
        note: str = "",
        status: str = "candidate",
    ) -> dict[str, Any]:
        source_text = extract_source_text(source_path)
        target = extract_target_table(target_path)
        if not source_text.strip():
            raise LearningError("No usable text found in the reference document.")
        sample_id = "ls_" + uuid.uuid4().hex[:12]
        safe_source = f"{sample_id}_{_safe_name(source_name or source_path.name)}"
        safe_target = f"{sample_id}_{_safe_name(target_name or target_path.name)}"
        stored_source = _checked(self.originals / safe_source)
        stored_target = _checked(self.targets / safe_target)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        requested_status = "verified" if str(status).lower() == "verified" else "candidate"
        provenance = build_provenance(source_text, target)
        summary = _review_summary(provenance)
        matched_count = sum(1 for item in provenance if item.get("matched"))
        sample = {
            "sample_id": sample_id,
            "name": str(sample_name or source_name or source_path.stem).strip()[:200],
            "task_type": str(task_type or "General structured extraction").strip()[:120],
            "schema_name": str(schema_name or "Default schema").strip()[:120],
            "note": str(note or "").strip()[:2000],
            "status": "candidate",
            "requested_status": requested_status,
            "enabled": True,
            "source": {
                "file_name": source_name or source_path.name,
                "stored_file": str(stored_source.relative_to(self.project_root)).replace("\\", "/"),
                "file_type": source_path.suffix.lower().lstrip("."),
                "sha256": _file_hash(source_path),
                "text": source_text,
            },
            "target": target,
            "provenance": provenance,
            "review": {**summary, "policy": "high_auto_medium_low_manual"},
            "quality": {
                "evidence_count": len(provenance),
                "matched_count": matched_count,
                "match_rate": round(matched_count / max(1, len(provenance)), 4),
                "high_count": summary["high"],
                "medium_count": summary["medium"],
                "low_count": summary["low"],
                "pending_review_count": summary["pending_count"],
            },
            "target_file": {
                "file_name": target_name or target_path.name,
                "stored_file": str(stored_target.relative_to(self.project_root)).replace("\\", "/"),
                "sha256": _file_hash(target_path),
            },
            "created_at": now,
            "updated_at": now,
            "version": 2,
        }
        with self._lock, ExitStack() as rollback:
            for src, dst in ((source_path, stored_source), (target_path, stored_target)):
                with src.open("rb") as source, dst.open("xb") as output:
                    rollback.callback(dst.unlink, missing_ok=True)
                    shutil.copyfileobj(source, output)
            _json_dump(self._sample_path(sample_id), sample)
            rollback.pop_all()
        return sample

    def set_status(self, sample_id: str, status: str) -> dict[str, Any]:
        with self._lock:
            item = self.get_sample(sample_id)
            status = str(status or "").lower()
            if status not in {"verified", "candidate", "rejected"}:
                raise LearningError("Status must be verified, candidate, or rejected.")
            if status == "verified":
                return self.complete_review(sample_id)
            item["status"] = status
            item["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _json_dump(self._sample_path(sample_id), item)
            return self._upgrade_sample(item)

    def set_enabled(self, sample_id: str, enabled: bool) -> dict[str, Any]:
        with self._lock:
            item = self.get_sample(sample_id)
            item["enabled"] = bool(enabled)
            item["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _json_dump(self._sample_path(sample_id), item)
            return item

    def review_evidence(
        self,
        sample_id: str,
        *,
        row_index: int,
        field: str,
        action: str = "confirm",
        source_text: str = "",
        source_block: str = "",
        review_note: str = "",
        candidate_index: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            item = self.get_sample(sample_id)
            evidence = None
            for ev in item.get("provenance") or []:
                if int(ev.get("row_index", -1)) == int(row_index) and str(ev.get("field") or "") == str(field):
                    evidence = ev
                    break
            if evidence is None:
                raise LearningError("No evidence found for this field.")
            action = str(action or "confirm").lower()
            if candidate_index is not None:
                candidates = evidence.get("candidates") or []
                if 0 <= int(candidate_index) < len(candidates):
                    c = candidates[int(candidate_index)]
                    evidence.update({
                        "source_block": str(c.get("block_id") or ""),
                        "source_start": int(c.get("source_start", -1) or -1),
                        "source_end": int(c.get("source_end", -1) or -1),
                        "source_text": str(c.get("source_text") or ""),
                        "match_type": str(c.get("match_type") or evidence.get("match_type") or "candidate"),
                        "matched_text": str(c.get("matched_text") or ""),
                    })
            manual_text = str(source_text or "").strip()
            if manual_text:
                evidence["source_text"] = manual_text[:5000]
                evidence["source_block"] = str(source_block or "manual")[:200]
                evidence["source_start"] = -1
                evidence["source_end"] = -1
                evidence["match_type"] = "manual_evidence"
                evidence["matched"] = True
            if action in {"confirm", "manual_confirm"}:
                if not str(evidence.get("source_text") or "").strip():
                    raise LearningError("Enter the source excerpt for this field before confirming.")
                evidence["review_status"] = "manual_confirmed" if manual_text or action == "manual_confirm" else "confirmed"
                evidence["needs_review"] = False
                evidence["review_note"] = str(review_note or "").strip()[:1000]
            elif action == "pending":
                evidence["review_status"] = "pending"
                evidence["needs_review"] = True
                evidence["review_note"] = str(review_note or "").strip()[:1000]
            elif action == "reject":
                evidence["review_status"] = "rejected"
                evidence["needs_review"] = True
                evidence["review_note"] = str(review_note or "").strip()[:1000]
            else:
                raise LearningError("Action must be confirm, manual_confirm, pending, or reject.")
            item["review"].update(_review_summary(item.get("provenance") or []))
            if not item["review"]["complete"]:
                item["review"].pop("completed_at", None)
                if item["status"] == "verified":
                    item["status"] = "candidate"
            item["quality"] = dict(item.get("quality") or {})
            item["quality"]["pending_review_count"] = item["review"]["pending_count"]
            item["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _json_dump(self._sample_path(sample_id), item)
            return item

    def complete_review(self, sample_id: str, *, set_verified: bool = True) -> dict[str, Any]:
        with self._lock:
            item = self.get_sample(sample_id)
            summary = _review_summary(item.get("provenance") or [])
            if summary["pending_count"] > 0:
                raise LearningError(f"Yellow or red matches pending review: {summary['pending_count']}.")
            if not summary["complete"]:
                raise LearningError("No fully reviewed evidence yet.")
            item["review"] = {**summary, "policy": "high_auto_medium_low_manual", "completed_at": time.strftime("%Y-%m-%d %H:%M:%S")}
            if set_verified:
                item["status"] = "verified"
            item["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            _json_dump(self._sample_path(sample_id), item)
            return item

    def delete_sample(self, sample_id: str, delete_files: bool = True) -> None:
        with self._lock:
            item = self.get_sample(sample_id)
            if delete_files:
                files = []
                for key, directory in (("source", self.originals), ("target_file", self.targets)):
                    rel = item.get(key, {}).get("stored_file")
                    if rel:
                        path = self.project_root / rel
                        if (path.parent != directory or not path.name.startswith(sample_id + "_")
                                or path.name != path.name.strip()):
                            raise LearningError("Invalid file path.")
                        files.append(_checked(path))
                for stored in files:
                    stored.unlink(missing_ok=True)
            path = self._sample_path(sample_id)
            if path.exists():
                path.unlink()
            self._sample_cache.pop(path, None)
            self._sample_versions.pop(str(sample_id), None)
            self._match_feature_cache.pop(str(sample_id), None)

    def stats(self) -> dict[str, Any]:
        items = self.list_samples()
        pending = sum(int((x.get("review") or {}).get("pending_count") or 0) for x in items)
        return {
            "total": len(items),
            "verified": sum(1 for x in items if x.get("status") == "verified"),
            "candidate": sum(1 for x in items if x.get("status") == "candidate"),
            "enabled": sum(1 for x in items if x.get("enabled", True)),
            "pending_evidence": pending,
            "settings": self.settings(),
        }

    def _sample_match_features(self, sample: dict[str, Any]) -> tuple[set[str], set[str]]:
        sid = str(sample.get("sample_id") or "")
        version = self._sample_versions.get(sid)
        cached = self._match_feature_cache.get(sid) if sid else None
        if cached is not None and cached[0] == version:
            return cached[1], cached[2]

        evidence_text = _dedup_evidence_text(sample.get("provenance") or [], max_chars=8000)
        sample_text = "\n".join([
            str(sample.get("name") or ""),
            str(sample.get("task_type") or ""),
            str(sample.get("schema_name") or ""),
            " ".join(sample.get("target", {}).get("columns") or []),
            evidence_text or str(sample.get("source", {}).get("text") or "")[:12000],
        ])
        s_tokens = _tokens(sample_text)
        schema_tokens = _tokens(
            " ".join(sample.get("target", {}).get("columns") or []) + " " + str(sample.get("task_type") or ""),
            limit=8000,
        )
        if sid:
            self._match_feature_cache[sid] = (version, s_tokens, schema_tokens)
        return s_tokens, schema_tokens

    def match_samples(self, *, source_text: str = "", source_name: str = "", requirement: str = "", top_k: int | None = None, for_prompt: bool = False) -> list[Match]:
        settings = self.settings()
        top_k = max(1, min(5, int(top_k or settings["top_k"])))
        query_text = "\n".join([str(source_name or ""), str(requirement or ""), str(source_text or "")[:30000]])
        q_tokens = _tokens(query_text)
        q_req_tokens = _tokens(requirement, limit=8000)
        matches: list[Match] = []
        require_approval = for_prompt or (settings["verified_only"] and settings["require_evidence_review"])
        for sample in self.list_samples():
            if require_approval and not _approved_for_prompt(sample):
                continue
            if not sample.get("enabled", True):
                continue
            if settings.get("verified_only", True) and sample.get("status") != "verified":
                continue
            if sample.get("status") == "rejected":
                continue
            if settings.get("require_evidence_review", True) and not bool((sample.get("review") or {}).get("complete", False)):
                continue
            s_tokens, schema_tokens = self._sample_match_features(sample)
            score = _jaccard(q_tokens, s_tokens)
            if q_req_tokens:
                score = score * 0.72 + _jaccard(q_req_tokens, schema_tokens) * 0.28
            if source_name and sample.get("source", {}).get("file_type"):
                suffix = Path(source_name).suffix.lower().lstrip(".")
                if suffix and suffix == str(sample["source"].get("file_type") or "").lower():
                    score += 0.025
            matches.append(Match(sample=sample, score=min(1.0, score)))
        matches.sort(key=lambda x: x.score, reverse=True)
        min_score = float(settings.get("min_score") or 0.0)
        return [m for m in matches if m.score >= min_score][:top_k]

    def build_few_shot_context(self, matches: Iterable[Match], max_chars: int | None = None) -> str:
        settings = self.settings()
        max_chars = int(max_chars or settings.get("max_prompt_chars") or 10000)
        chunks: list[str] = []
        used_chars = 0
        for idx, match in enumerate(matches, start=1):
            sample = match.sample
            if not _approved_for_prompt(sample):
                continue
            target = sample.get("target") or {}
            rows = target.get("rows") or []
            example_target = {"columns": target.get("columns") or [], "rows": rows[:6]}
            evidence_excerpt = _dedup_evidence_text(sample.get("provenance") or [], row_indexes=set(range(min(6, len(rows)))), max_chars=3500)
            if not evidence_excerpt:
                evidence_excerpt = str(sample.get("source", {}).get("text") or "")[:3000]
            chunk = (
                f"【人工确认标准样本 {idx}】\n"
                f"样本名称：{sample.get('name','')}\n"
                f"任务类型：{sample.get('task_type','')}\n"
                f"Schema：{sample.get('schema_name','')}\n"
                f"相似度：{match.score:.3f}\n"
                f"与标准结果对应的已确认原文证据：\n{evidence_excerpt}\n"
                f"人工确认标准输出：\n{json.dumps(example_target, ensure_ascii=False)}\n"
            )
            if used_chars + len(chunk) > max_chars:
                break
            chunks.append(chunk)
            used_chars += len(chunk)
        if not chunks:
            return ""
        return (
            "\n\n===== A23 系统学习：人工确认标准样本 =====\n"
            "以下案例均来自人工确认的标准结果，并优先使用已核对的对应原文证据。"
            "请学习字段含义、记录粒度、单位、格式和缺失值处理方式；只能依据当前待处理原文提取事实，"
            "严禁把案例中的具体数值或实体复制到当前结果。\n\n"
            + "\n".join(chunks)
            + "\n===== 标准样本结束 =====\n"
        )

    def enhance_requirement(self, requirement: str, *, source_path: Path | str | None = None, source_name: str = "") -> str:
        settings = self.settings()
        original = str(requirement or "")
        if not settings.get("enabled"):
            return original
        source_text = ""
        if source_path:
            try:
                path = Path(source_path)
                if path.exists():
                    source_text = extract_source_text(path)
                    source_name = source_name or path.name
            except Exception:
                source_text = ""
        matches = self.match_samples(source_text=source_text, source_name=source_name, requirement=original, for_prompt=True)
        context = self.build_few_shot_context(matches)
        if not context:
            return original
        return original + context
