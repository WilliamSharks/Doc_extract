# -*- coding: utf-8 -*-
"""Small offline benchmark for the optimized CPU/IO hot paths."""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.generic_regex_rule_library import GenericRegexRuleLibrary
from backend.learning.service import LearningService, build_provenance


def bench_regex() -> float:
    text = ("2026年9月12日，北京某公司收入12,345.67万元，同比增长15.2%，联系人张三，电话13800138000。\n" * 80)
    start = time.perf_counter()
    for _ in range(20):
        GenericRegexRuleLibrary().extract_candidates(text)
    return time.perf_counter() - start


def bench_provenance() -> float:
    source = "\n".join(
        f"城市{i} GDP总量 {1000+i}.5 亿元 常住人口 {500+i} 万人 财政收入 {80+i}.2 亿元"
        for i in range(120)
    )
    target = {
        "columns": ["城市", "GDP总量（亿元）", "常住人口（万人）", "财政收入（亿元）"],
        "rows": [
            {
                "城市": f"城市{i}",
                "GDP总量（亿元）": f"{1000+i}.5",
                "常住人口（万人）": str(500 + i),
                "财政收入（亿元）": f"{80+i}.2",
            }
            for i in range(25)
        ],
    }
    start = time.perf_counter()
    build_provenance(source, target)
    return time.perf_counter() - start


def bench_learning_match() -> float:
    with tempfile.TemporaryDirectory() as td:
        service = LearningService(Path(td))
        service.update_settings({"enabled": True, "verified_only": True, "require_evidence_review": False, "top_k": 3})
        for i in range(120):
            sample = {
                "sample_id": f"s{i}", "name": f"样本{i}", "task_type": "企业经营数据", "schema_name": "经营表",
                "status": "verified", "enabled": True,
                "source": {"file_type": "txt", "text": "北京公司 收入 利润 增长率 联系人"},
                "target": {"columns": ["公司", "收入", "利润", "增长率"], "rows": []},
                "provenance": [], "review": {"complete": True}, "quality": {},
                "created_at": "2026-01-01", "updated_at": "2026-01-01", "version": 2,
            }
            (service.samples_dir / f"s{i}.json").write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")
        service.match_samples(source_text="北京公司收入增长率数据", source_name="a.txt", requirement="提取公司收入利润增长率")
        start = time.perf_counter()
        for _ in range(60):
            service.match_samples(source_text="北京公司收入增长率数据", source_name="a.txt", requirement="提取公司收入利润增长率")
        return time.perf_counter() - start


if __name__ == "__main__":
    print(f"regex_candidates_20x: {bench_regex():.4f}s")
    print(f"provenance_25_rows: {bench_provenance():.4f}s")
    print(f"learning_match_60x_120_samples: {bench_learning_match():.4f}s")
