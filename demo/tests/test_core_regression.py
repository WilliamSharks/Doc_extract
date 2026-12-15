# -*- coding: utf-8 -*-
import builtins
import io
import json
import os
from pathlib import Path
import symtable
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import api_client, load_test_app
from openpyxl import Workbook
from backend.generic_regex_rule_library import GenericRegexRuleLibrary, find_nearby_value_candidates
from backend.learning.service import LearningService, build_provenance
from backend.parser import parse_xlsx_file
from backend.data_writer import DEFAULT_OUTPUT_DIR, save_json_to_excel


class RegexRegressionTests(unittest.TestCase):
    def test_candidates_and_nearby_semantics(self):
        text = "2026年9月12日，北京某公司收入12,345.67万元，同比增长15.2%，联系人张三，电话13800138000。"
        lib = GenericRegexRuleLibrary()
        candidates = lib.extract_candidates(text)
        self.assertIn("2026-09-12", candidates["categories"].get("date", []))
        self.assertIn("12345.67万元", candidates["categories"].get("money", []))
        self.assertIn("15.2%", candidates["categories"].get("percentage", []))
        self.assertIn("13800138000", candidates["categories"].get("phone", []))

        nearby = find_nearby_value_candidates(text, ["收入", "联系人"], window=60, library=lib)
        self.assertEqual(nearby["收入"][0], "12345.67万元")
        self.assertEqual(nearby["联系人"][0], "张三")


class LearningRegressionTests(unittest.TestCase):
    def test_provenance_scores_are_stable(self):
        source = "北京 GDP总量 1000.5 亿元 常住人口 500 万人\n上海 GDP总量 1200.5 亿元 常住人口 600 万人"
        target = {
            "columns": ["城市", "GDP总量（亿元）", "常住人口（万人）"],
            "rows": [
                {"城市": "北京", "GDP总量（亿元）": "1000.5", "常住人口（万人）": "500"},
                {"城市": "上海", "GDP总量（亿元）": "1200.5", "常住人口（万人）": "600"},
            ],
        }
        result = build_provenance(source, target)
        self.assertEqual(len(result), 6)
        first = result[0]
        self.assertEqual(first["row_index"], 0)
        self.assertEqual(first["field"], "城市")
        self.assertEqual(first["source_block"], "b1")
        self.assertEqual(first["confidence"], "high")

    def test_match_cache_invalidates_after_file_change(self):
        with tempfile.TemporaryDirectory() as td:
            service = LearningService(Path(td))
            service.update_settings({
                "enabled": True,
                "verified_only": True,
                "require_evidence_review": False,
                "min_score": 0,
                "top_k": 1,
            })
            sample_path = service.samples_dir / "sample1.json"
            sample = {
                "sample_id": "sample1",
                "name": "经营样本",
                "task_type": "经营数据",
                "schema_name": "经营表",
                "status": "verified",
                "enabled": True,
                "source": {"file_type": "txt", "text": "北京 公司 收入 利润 增长率"},
                "target": {"columns": ["公司", "收入", "利润", "增长率"], "rows": []},
                "provenance": [],
                "review": {"complete": True},
                "quality": {},
                "created_at": "2026-01-01 00:00:00",
                "updated_at": "2026-01-01 00:00:00",
                "version": 2,
            }
            sample_path.write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")
            first = service.match_samples(requirement="提取北京公司收入利润增长率", source_name="a.txt")[0].score

            sample["source"]["text"] = "海洋 气象 风速 浪高 船舶"
            sample_path.write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")
            # Explicitly bump mtime for filesystems with coarse timestamp behavior.
            stat = sample_path.stat()
            os.utime(sample_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            second = service.match_samples(requirement="提取北京公司收入利润增长率", source_name="a.txt")[0].score
            self.assertLess(second, first)


class ParserRegressionTests(unittest.TestCase):
    def test_legacy_template_accepts_english_source_labels(self):
        load_test_app()
        from backend.embedded import excel_backend

        row = {'Source sheet': '一月', '城市': '北京', 'Source page': '3'}
        payload = {'columns': list(row), 'rows': [row]}
        expected = {'来源工作表': '一月', '城市': '北京', '来源页码': '3'}
        parsed = excel_backend.excel_parse_excel_with_llm(payload, 'source.xlsx', 'offline', '', list(expected), {})
        self.assertEqual(parsed['rows'], [expected])
        with patch.object(excel_backend, 'excel_ai_detect_row_structure', return_value={'table_type': 'wide'}):
            filled, _ = excel_backend.excel_prepare_rows_for_template([row], list(expected), 'offline')
        self.assertEqual(filled, [expected])
        self.assertEqual(row['Source sheet'], '一月')

    def test_multisheet_source_labels_preserve_user_headers(self):
        load_test_app()
        from backend.embedded.excel_backend import excel_extract_excel_rows

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'source.xlsx'
            workbook = Workbook()
            workbook.active.title = '一月'
            workbook.active.append(['城市', '收入'])
            workbook.active.append(['北京', 100])
            for label in ('来源工作表', 'Source sheet'):
                sheet = workbook.create_sheet(label)
                sheet.append(['城市', label])
                sheet.append(['武汉', '原始值'])
            workbook.save(path)
            workbook.close()
            rows = excel_extract_excel_rows(str(path))['rows']
            self.assertEqual(rows[0], {'Source sheet': '一月', '城市': '北京', '收入': '100'})
            self.assertEqual(rows[1]['来源工作表'], '原始值')
            self.assertEqual(rows[2]['Source sheet'], '原始值')
            self.assertEqual(rows[2]['Source sheet (input)'], 'Source sheet')

    def test_pdf_page_labels_preserve_extracted_fields(self):
        load_test_app()
        from backend.embedded import pdf_backend

        pages = [{'page': 3, 'text': '城市 武汉 收入 1234'}]
        self.enterContext(patch.object(pdf_backend, 'pdf__extract_pdf_pages_for_completeness', return_value=pages))
        self.enterContext(patch.object(pdf_backend, 'pdf__extract_aligned_pdf_table_rows', return_value=([], {})))
        model = self.enterContext(patch.object(pdf_backend, 'pdf__analyze_pdf_text_chunk_with_openai_sdk'))
        for metadata, expected in (({}, {'Source page': '3-3'}), ({'来源页码': '3'}, {'来源页码': '3'})):
            row = {'城市': '武汉', '收入': '1234'}
            model.return_value = json.dumps([row | metadata])
            result = pdf_backend.pdf_maybe_improve_pdf_completeness('source.pdf', 'source.pdf', 'offline', '', [], {}, {})
            self.assertEqual(result['rows'], [row | expected])

    def test_xlsx_output_shape_is_compatible(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sample.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.title = "数据"
            ws.append(["城市", "收入"])
            ws.append(["北京", 123])
            ws.append(["上海", 456])
            wb.save(path)
            text = parse_xlsx_file(str(path))
            self.assertIn("【工作表】数据", text)
            self.assertIn("城市,收入", text)
            self.assertIn("北京,123", text)


class DataWriterRegressionTests(unittest.TestCase):
    def test_default_filename_and_invalid_json(self):
        path_value, message = save_json_to_excel('{"城市":"武汉"}')
        self.assertEqual(message, "Success")
        output = Path(path_value)
        self.addCleanup(output.unlink, missing_ok=True)
        self.assertEqual(output.name, "Extraction_Results.xlsx")
        self.assertEqual(save_json_to_excel(""), (None, "No valid JSON data found."))

    def test_output_is_kept_inside_project_test_files(self):
        filename = "_a23_writer_regression.xlsx"
        path_value, message = save_json_to_excel('prefix {"字段":"值"} suffix', filename)
        self.assertEqual(message, "Success")
        path = Path(path_value)
        try:
            self.assertTrue(path.exists())
            self.assertEqual(path.parent.resolve(), DEFAULT_OUTPUT_DIR.resolve())
        finally:
            path.unlink(missing_ok=True)


class ArchitectureRegressionTests(unittest.TestCase):
    def test_embedded_backends_have_no_unresolved_global_dependencies(self):
        project_root = Path(__file__).resolve().parents[1]
        files = [
            project_root / "backend" / "embedded" / "excel_backend.py",
            project_root / "backend" / "embedded" / "docx_backend.py",
            project_root / "backend" / "embedded" / "pdf_backend.py",
        ]
        builtin_names = set(dir(builtins))
        for path in files:
            source = path.read_text(encoding="utf-8")
            table = symtable.symtable(source, str(path), "exec")
            module_defs = {
                symbol.get_name()
                for symbol in table.get_symbols()
                if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()
            }
            unresolved = set()

            def walk(scope):
                for symbol in scope.get_symbols():
                    name = symbol.get_name()
                    if not (symbol.is_referenced() and symbol.is_global()):
                        continue
                    if name in module_defs or name in builtin_names or name == "__file__":
                        continue
                    # Word/PDF modules intentionally import the legacy excel_*
                    # compatibility namespace dynamically at module import time.
                    if path.name in {"docx_backend.py", "pdf_backend.py"} and name.startswith("excel_"):
                        continue
                    unresolved.add(name)
                for child in scope.get_children():
                    walk(child)

            walk(table)
            self.assertEqual(unresolved, set(), f"{path.name}: unresolved globals {sorted(unresolved)}")



class RouterCompatibilityTests(unittest.TestCase):
    def test_generated_names_and_legacy_title_cleanup(self):
        load_test_app()
        from backend.unified import application
        from backend.embedded.excel_backend import excel__history_generated_file_name
        from docx import Document

        for filename in ("Smart_Extraction_Results_1.xlsx", "Extraction_Results_1.docx", "Batch_Export_1.xlsx",
                         "1_Filled_example.xlsx", "Combined_Results_1_example.xlsx", "1_台账.xlsx", "1_已填充_示例.xlsx",
                         "批量导出汇总_1.xlsx", "多源融合汇总_1_示例.xlsx"):
            self.assertTrue(excel__history_generated_file_name(filename), filename)
        self.assertFalse(excel__history_generated_file_name("template_1_user.xlsx"))
        for generate in (application._history_output_filename, application._table_edit_output_filename,
                         application._table_edit_docx_output_filename):
            self.assertTrue(generate().startswith("Edited_Extraction_Results_"))
            self.assertTrue(generate("报表.xlsx").startswith("Edited_报表_"))
        document = Document()
        for title in ("智能提取结果", "批量智能提取结果", "批量提取结果", "收入报告"):
            document.add_paragraph(title)
        application._remove_unnecessary_docx_titles(document)
        self.assertEqual([paragraph.text for paragraph in document.paragraphs], ["收入报告"])

    def test_public_routes_remain_available(self):
        main = load_test_app()
        paths = {getattr(route, "path", "") for route in main.app.routes}
        required = {
            "/upload",
            "/llm/parse",
            "/llm/parse/batch",
            "/task/{task_id}/result",
            "/task/{task_id}/cancel",
            "/save",
            "/batch/save",
            "/export/excel",
            "/export/docx",
            "/autofill",
            "/llm/config/status",
            "/learning/settings",
        }
        self.assertTrue(required.issubset(paths))
        self.assertTrue(callable(main.excel_parse_llm_json))
        self.assertTrue(callable(main.docx_validate_parsed_result))
        self.assertTrue(callable(main.pdf_parse_llm_json))
        from backend.database import engine
        engine.dispose()

    def test_docx_parse_route_resolves_model_helpers_after_module_split(self):
        from docx import Document
        main = load_test_app()
        from backend.embedded import docx_backend
        from backend.database import SessionLocal, ParseTask, engine

        original_background = docx_backend.docx_background_parse_task
        task_id = None
        file_path = None
        try:
            # Exercise the exact route that previously failed before any LLM call.
            docx_backend.docx_background_parse_task = lambda *args, **kwargs: None
            main.docx_background_parse_task = docx_backend.docx_background_parse_task

            stream = io.BytesIO()
            document = Document()
            document.add_paragraph("模块拆分回归测试")
            document.save(stream)

            client = self.enterContext(api_client(main.app))
            uploaded = client.post(
                "/upload",
                files={
                    "file": (
                        "architecture-regression.docx",
                        stream.getvalue(),
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                },
            )
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            task_id = uploaded.json()["task_id"]

            parsed = client.post(
                "/llm/parse",
                data={"task_id": task_id, "model": "Kimi", "user_requirement": "提取字段"},
            )
            self.assertEqual(parsed.status_code, 200, parsed.text)
            self.assertEqual(parsed.json()["task_id"], task_id)
        finally:
            docx_backend.docx_background_parse_task = original_background
            main.docx_background_parse_task = original_background
            if task_id:
                db = SessionLocal()
                try:
                    task = db.query(ParseTask).filter(ParseTask.task_id == task_id).first()
                    if task:
                        file_path = task.file_path
                        db.delete(task)
                        db.commit()
                finally:
                    db.close()
            if file_path:
                Path(file_path).unlink(missing_ok=True)
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
