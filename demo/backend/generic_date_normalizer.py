
"""
generic_date_normalizer.py

通用本地日期规范化模块
目标：
1. 先用本地规则识别并统一各种日期格式
2. 统一成 YYYY-MM-DD
3. 支持 DataFrame 级别处理，便于在送给 AI 前先清洗
4. 不依赖具体业务表头，但会优先处理“像日期的列”
"""

from __future__ import annotations
import re
from typing import Any, Dict, List, Optional, Tuple
import pandas as pd


def normalize_label(text: str) -> str:
    if text is None:
        return ""
    text = str(text).strip().lower().replace("\n", "").replace("\r", "")
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[()（）\[\]【】{}<>《》'\"`·,，。:：;；/\\|_\-]", "", text)
    return text


def _excel_serial_to_date(value: Any) -> Optional[pd.Timestamp]:
    try:
        if isinstance(value, (int, float)) and 20000 <= float(value) <= 60000:
            # Excel 1900 date system
            origin = pd.Timestamp("1899-12-30")
            return (origin + pd.to_timedelta(int(float(value)), unit="D")).normalize()
    except Exception:
        pass
    return None


def parse_date_value(value: Any) -> Optional[pd.Timestamp]:
    if value is None:
        return None

    # pandas/native datetime
    try:
        if isinstance(value, pd.Timestamp):
            return value.normalize()
    except Exception:
        pass

    serial_dt = _excel_serial_to_date(value)
    if serial_dt is not None:
        return serial_dt

    s = str(value).strip()
    if not s:
        return None

    s = s.replace("年", "-").replace("月", "-").replace("日", "")
    s = s.replace("/", "-").replace(".", "-")
    s = s.replace("—", "-").replace("–", "-").replace("~", "-").replace("～", "-")
    s = re.sub(r"\s+", " ", s).strip()

    # keep only the first obvious date if noisy text contains one
    m = re.search(r"(20\d{2}-\d{1,2}-\d{1,2})", s)
    if m:
        s = m.group(1)

    try:
        ts = pd.to_datetime(s, errors="coerce")
        if pd.isna(ts):
            return None
        return pd.Timestamp(ts).normalize()
    except Exception:
        return None


def format_date_ymd(value: Any) -> str:
    dt = parse_date_value(value)
    if dt is None:
        return ""
    return dt.strftime("%Y-%m-%d")


def detect_date_like_columns(df: pd.DataFrame, sample_size: int = 100) -> List[str]:
    scored: List[Tuple[str, float]] = []

    for col in df.columns:
        col_name = str(col)
        ncol = normalize_label(col_name)

        bonus = 0.0
        if any(k in ncol for k in ["日期", "时间", "date", "day", "month", "year", "统计时间", "报告时间"]):
            bonus += 0.35

        series = df[col].dropna().head(sample_size)
        if len(series) == 0:
            continue

        hit = 0
        for v in series:
            if parse_date_value(v) is not None:
                hit += 1

        ratio = hit / max(len(series), 1)
        score = ratio + bonus

        if score >= 0.5:
            scored.append((col_name, score))

    scored.sort(key=lambda x: x[1], reverse=True)
    return [c for c, _ in scored]


def normalize_date_columns_in_df(
    df: pd.DataFrame,
    explicit_columns: Optional[List[str]] = None,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    out = df.copy()

    chosen_cols: List[str] = []
    if explicit_columns:
        existing = {str(c) for c in df.columns}
        for col in explicit_columns:
            if str(col) in existing:
                chosen_cols.append(str(col))

    if not chosen_cols:
        chosen_cols = detect_date_like_columns(out)

    diag: Dict[str, Any] = {
        "normalized_date_columns": [],
        "date_column_candidates": chosen_cols[:],
    }

    for col in chosen_cols:
        before_non_empty = int(out[col].astype(str).str.strip().ne("").sum())
        normalized_values = []
        parsed_count = 0

        for v in out[col].tolist():
            normalized = format_date_ymd(v)
            if normalized:
                parsed_count += 1
                normalized_values.append(normalized)
            else:
                normalized_values.append("" if v is None else str(v).strip())

        out[col] = normalized_values
        diag["normalized_date_columns"].append({
            "column": col,
            "before_non_empty": before_non_empty,
            "parsed_count": parsed_count,
        })

    return out, diag
