"""Exercise real mixed uploads, template reading, filtering and provenance offline."""

import csv
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document
import httpx
from openpyxl import Workbook

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from tests.test_pdf_captions import chinese
from tests.test_pdf_columns import CJK
from tests.test_pdf_golden import grid, pdf_bytes


DATE_RANGE = "只提取 2025-02-01 至 2025-02-28 的明细，每笔一行"
LEDGER = [
    ("ID", "Date", "Amount", "Line"),
    ("W01", "2025-01-31", "91.00", "R1"),
    ("W02", "2025-02-01", "12.34", "R2"),
    ("W02", "2025-02-15", "12.34", "R3"),
    ("W02", "2025-02-15", "0", "R4"),
    ("W03", "2025-02-28", "17.10", "R5"),
    ("W04", "2025-03-01", "92.00", "R6"),
]
CITIES = [
    ("省份", "城市", "GDP（亿元）"),
    ("广东省", "深圳市", "5091.50"),
    ("江苏省", "苏州市", "7500"),
    ("广东省", "中山市", "5000"),
    ("广东省", "汕头市", "4999.99"),
    ("广东省", "广州市", "5000.01"),
]


def word_bytes(rows):
    doc = Document()
    table = doc.add_table(rows=0, cols=len(rows[0]))
    for values in rows:
        for cell, value in zip(table.add_row().cells, values, strict=True):
            cell.text = value
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue()


def pdf_grid(rows):
    # Courier handles the ledger. Draw non-ASCII cells in the same grid with
    # the built-in CJK map so the city names reach the real PDF text layer.
    cells = [[v if v.isascii() else "" for v in row] for row in rows]
    labels = [chinese(v, 28 + 110 * column, 284 - 24 * index)
              for index, row in enumerate(rows) for column, v in enumerate(row) if not v.isascii()]
    return b"\n".join([grid(cells), *labels])


def source_files(rows, *, pdf_only=False):
    pdf = pdf_bytes(pdf_grid(rows), extra_fonts=CJK)
    if pdf_only:
        return {"data.pdf": pdf}
    book = Workbook()
    book.active.append(rows[0])
    book.active.append(["wrong-sheet"] * len(rows[0]))
    sheet = book.create_sheet("Source")
    for row in rows:
        sheet.append(row)
    output = BytesIO()
    book.save(output)
    book.close()
    text = "\n".join(" | ".join(row) for row in rows)
    csv_text = StringIO()
    csv.writer(csv_text).writerows(rows)
    markdown = text.splitlines()
    markdown.insert(1, " | ".join("---" for _ in rows[0]))
    records = [dict(zip(rows[0], row, strict=True)) for row in rows[1:]]
    html = "<table>" + "".join("<tr><td>" + "</td><td>".join(row) + "</td></tr>" for row in rows) + "</table>"
    return {
        "data.xlsx": output.getvalue(),
        "data.docx": word_bytes(rows),
        "data.txt": text.encode(),
        "data.csv": csv_text.getvalue().encode(),
        "data.md": "\n".join(markdown).encode(),
        "data.json": json.dumps(records, ensure_ascii=False).encode(),
        "data.htm": html.encode(),
        "data.html": ("<!doctype html><html><body>" + html + "</body></html>").encode(),
        "data.pdf": pdf,
    }


class UnifiedExtractionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        app = load_test_app().app
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {
            "HISTORY_FILE_DIR": str(root), "PDF_TRACE_ENABLED": "1",
            "PDF_COMPLETENESS_RETRY": "0",
        }))
        self.client = self.enterContext(api_client(app))

    def test_single_upload_configured_word_reads_tail_and_ignores_sample_conditions(self):
        from backend import llm_controller
        from backend.unified import application

        doc = Document()
        doc.add_paragraph("中国销量报告。")
        doc.add_paragraph(("正文示例段落。" * 18000) + "\nLAST-RECORD")
        stream = BytesIO()
        doc.save(stream)
        submitted = self.client.post("/upload", files={"file": ("report.docx", stream.getvalue())})
        task = submitted.raise_for_status().json()["task_id"]
        example = "金额大于999999，日期 2000-01-01"
        bodies = []

        def extract_chunk(text, requirement, engine):
            self.assertIn(example, requirement)
            self.assertEqual(llm_controller.model_kwargs_from_engine(engine)["model"], "offline-long")
            bodies.append(text)
            return '[{"金额":"10.000","编号":"007"}]' if "LAST-RECORD" in text else "[]"

        with patch.object(application, "a23_learning_service") as learning, \
                patch.object(llm_controller, "_extract_one_chunk", side_effect=extract_chunk):
            learning.enhance_requirement.return_value = "提取金额\n" + example
            self.client.post("/llm/parse", data={"task_id": task, "provider": "ollama",
                             "provider_type": "local", "llm_model": "offline-long",
                             "user_requirement": "提取金额"}).raise_for_status()
        result = self.client.get(f"/task/{task}/result").raise_for_status().json()
        self.assertEqual(result["status"], "parsed", result.get("details"))
        self.assertGreater(sum(map(len, bodies)), 120000)
        self.assertEqual(sum(body.count("中国销量报告。") for body in bodies), 1)
        self.assertEqual(result["rows"], [{"金额": "10.000", "编号": "007"}])
        self.assertEqual(result["user_requirement"], "提取金额")
        self.assertNotIn(example, str(result))

    def test_pdf_primary_pass_covers_late_pages_without_supplement(self):
        from backend import layout, llm_controller
        from backend.embedded import pdf_backend
        from tests.test_pdf_layout import page

        seen = []

        def extract_chunk(body, instruction, engine):
            seen.append(body)
            self.assertIn("不要拼接跨页残行", instruction)
            return '[{"ID":"last"}]' if "LAST-PAGE" in body else "[]"

        with layout.capture() as notices, patch("pdfplumber.open") as opened, \
                patch.object(llm_controller, "_extract_one_chunk", side_effect=extract_chunk):
            opened.return_value.__enter__.return_value.pages = [page("body " * 25000), page("LAST-PAGE")]
            rows = json.loads(pdf_backend.pdf_analyze_document("long.pdf", "ollama", "ID"))
        self.assertEqual(rows, [{"ID": "last"}])
        self.assertEqual(sum(body.count("LAST-PAGE") for body in seen), 1)
        self.assertNotIn("pdf_limit", [item["code"] for item in notices])

    def test_pdf_table_sent_once_per_pass_keeps_physical_duplicates_and_heading(self):
        from backend.embedded import pdf_backend as pdf
        from tests.test_pdf_layout import page

        plain = "ID Amount\nReport title\nID   Amount\nW01  0\nW01  0\nTail"
        grid_rows = [["ID", "Amount"], ["W01", "0"], ["W01", "0"]]
        with patch("pdfplumber.open") as opened:
            opened.return_value.__enter__.return_value.pages = [page(plain, rows=[grid_rows])]
            primary = pdf.pdf__read_file_for_langchain("ledger.pdf", full=True)
            retry = pdf.pdf__extract_pdf_pages_for_completeness("ledger.pdf", model_input=True)[0]["text"]
            for text in (primary, retry):
                self.assertIn("ID Amount\nReport title", text)
                self.assertIn("Tail", text)
                self.assertEqual(text.count("W01"), 2)
                self.assertEqual(text.count("W01 | 0"), 2)
            opened.return_value.__enter__.return_value.pages = [page("W01 0\nTail", rows=[grid_rows])]
            self.assertIn("W01 0\nTail", pdf.pdf__read_file_for_langchain("other.pdf", full=True))

    def test_supplement_rejects_cross_row_recombination(self):
        from backend.embedded import pdf_backend
        text = "ID | Date | Amount\nW01 | 2025-01-01 | 0010\nW02 | 2025-02-01 | 0"
        good = {"ID": "W02", "Date": "2025-02-01", "Amount": 0}
        valid, rejected = pdf_backend.pdf__validate_supplement_rows(
            [good, dict(good, Amount="0010"), dict(good, Amount="3456")], text, ["ID", "Amount"])
        self.assertEqual(valid, [good])
        self.assertEqual(rejected, 2)
        for source in ("ID | Amount\nORD001 | 15", "Order ORD001, amount 15"):
            real = {"ID": "ORD001", "Amount": "15"}
            valid, rejected = pdf_backend.pdf__validate_supplement_rows(
                [real, dict(real, Amount="990")], source, ["ID", "Amount"])
            self.assertEqual(valid, [real])
            self.assertEqual(rejected, 1)

    def extract(self, rows, requirement, template=None, *, supplement=None):
        files = source_files(rows, pdf_only=bool(supplement))
        parts = [("files", item) for item in files.items()]
        if template:
            parts.append(("template_file", ("guide.docx", template)))
        data = {
            "provider_type": "local", "provider": "ollama", "llm_model": "offline-ledger",
            "base_url": "http://127.0.0.1:11434/v1", "user_requirement": requirement,
            "source_sheets": json.dumps(["Source" if name.endswith(".xlsx") else "" for name in files]),
        }
        prompts = []
        # Deliberately return every candidate, even those outside the request.
        # Only the backend can account for the expected exclusions.
        candidates = [dict(zip(rows[0], row, strict=True)) for row in rows[1:]]

        def respond(transport, request):
            body = json.loads(request.content)
            prompts.append((str(request.url), body["model"], body["messages"][-1]["content"]))
            # Omit R3..R6 in the first pass. In the grid case the model still
            # misses them on retry, so only the physical table can recover them.
            output = candidates[:2] if supplement and (len(prompts) == 1 or supplement == "grid") else candidates
            return httpx.Response(200, json={
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps(output, ensure_ascii=False),
                }}],
            })

        with patch.object(httpx.HTTPTransport, "handle_request", respond):
            batch = self.client.post("/llm/parse/batch", files=parts, data=data)
            batch.raise_for_status()
            tasks = batch.json()["tasks"]
            self.assertEqual([task["filename"] for task in tasks], list(files))
            results = {}
            for task in tasks:
                result = self.client.get(f"/task/{task['task_id']}/result").raise_for_status().json()
                name = task["filename"]
                self.assertEqual(result["status"], "parsed", (name, result.get("details")))
                self.assertEqual(result["mode"], "rows", name)
                self.assertEqual(result["source_file"], name)
                self.assertEqual(result["user_requirement"], requirement)
                self.assertEqual(result["requirement_filter"]["before_count"], len(candidates),
                                 (name, result.get("pdf_completeness_diagnostics")))
                calls = 2 if supplement else int(name not in ("data.xlsx", "data.csv", "data.json"))
                if name in ("data.csv", "data.json"):
                    self.assertEqual(result["extraction_method"], "native_" + name.split(".")[-1])
                self.assertEqual(result.get("usage", {}).get("requests", 0), calls, name)
                results[name] = result

        if "data.xlsx" in results:
            source = results["data.xlsx"]["source_document"]["html"]
            self.assertIn('data-source-sheet="Source"', source)
            self.assertNotIn("wrong-sheet", source)
        self.assertEqual(len(prompts), 2 if supplement else 6)
        for url, model, prompt in prompts:
            self.assertEqual(url, "http://127.0.0.1:11434/v1/chat/completions")
            self.assertEqual(model, "offline-ledger")
            self.assertIn(requirement, prompt)
            self.assertIn(rows[1][1], prompt)
            self.assertIn(rows[-1][1], prompt)
            if template:
                self.assertIn('["ID", "Amount"]', prompt)
            else:
                self.assertNotIn("【输出模板字段】", prompt)
        return results

    def assert_rows(self, results, labels, expected):
        for name, result in results.items():
            with self.subTest(name=name):
                self.assertTrue(set(labels).issubset(result["columns"]), result["columns"])
                actual = [tuple(row[label] for label in labels) for row in result["rows"]]
                self.assertEqual(actual, expected)
                self.assertEqual(result["row_count"], len(expected))
                self.assertEqual(result["requirement_filter"]["after_count"], len(expected))
                self.assertEqual(result["preview_rows"], result["rows"])

    def test_word_template_keeps_dates_and_distinct_records_with_the_same_id(self):
        from backend import extraction

        template = word_bytes([("ID", "Amount"), ("{ID}", "{{Amount}}")])
        with patch.object(extraction, "word_template_headers", wraps=extraction.word_template_headers) as read:
            results = self.extract(LEDGER, DATE_RANGE, template)
        read.assert_called_once()
        self.assert_rows(results, LEDGER[0], LEDGER[2:6])
        for name, result in results.items():
            self.assertEqual(result.get("template_headers"), ["ID", "Amount"], name)
        pdf = results["data.pdf"]
        amounts = [item for item in pdf["trace_items"] if item["field"] == "Amount"]
        self.assertEqual([(item["row_index"], item["value"], item["source_selector"]) for item in amounts],
                         [(index, row[2], f"pdf:p1:t1:r{index + 3}:c3")
                          for index, row in enumerate(LEDGER[2:6])])
        for item in amounts:
            self.assertIn(f'data-source-cell="{item["source_selector"]}"', pdf["source_document"]["html"])
        for name in ("data.csv", "data.json"):
            source = results[name]["source_document"]["html"]
            amounts = [item for item in results[name]["trace_items"] if item["field"] == "Amount"]
            self.assertEqual([item["source_block"] for item in amounts],
                             [f"record-{i}" for i in range(1, 5)])
            self.assertIn('data-source-block="record-3"', source)
            self.assertIn("R4", amounts[2]["source_context"])

    def test_native_text_keeps_duplicate_positions_and_escaped_raw_source(self):
        from backend.extraction import extract_source
        from unittest.mock import Mock

        for ext, text in (
                ("csv", 'ID,Note,Amount\r\n001,"<tag>\r\ntext",0.0100\r\n001,"<tag>\r\ntext",0.0100'),
                ("json", '[{"ID":"001","Note":"<tag>","Amount":0.0100},{"ID":"001","Note":"<tag>","Amount":0.0100}]')):
            path = Path(os.environ["HISTORY_FILE_DIR"]) / ("test." + ext)
            path.write_bytes(text.encode())
            model = Mock(side_effect=AssertionError("unexpected model call"))
            result = extract_source(str(path), path.name, "ollama", "Extract ID, Amount", "", "", model)
            self.assertEqual(result["rows"], [{"ID": "001", "Amount": "0.0100"}] * 2)
            self.assertIn("&lt;tag&gt;", result["source_document"]["html"])
            self.assertNotIn("<tag>", result["source_document"]["html"])
            self.assertEqual([item["source_block"] for item in result["trace_items"] if item["field"] == "ID"],
                             ["record-0", "record-1"])
            model.assert_not_called()

    def test_no_template_combines_province_and_strict_gdp_threshold(self):
        results = self.extract(CITIES, "只提取广东省 GDP 超过 5000 亿元的城市")
        self.assert_rows(results, CITIES[0], [CITIES[1], CITIES[5]])

    def test_pdf_supplement_recovers_zero_and_same_id_before_date_filtering(self):
        template = word_bytes([("ID", "Amount"), ("{ID}", "{{Amount}}")])
        for supplement in ("grid", "model"):
            with self.subTest(supplement=supplement), patch.dict(os.environ, {
                "PDF_COMPLETENESS_RETRY": "1", "PDF_COMPLETENESS_ALWAYS": "1",
                "PDF_ALIGNED_TABLE_SUPPLEMENT": "1" if supplement == "grid" else "0",
                "PDF_SUPPLEMENT_REQUIRE_EVIDENCE": "1",
            }):
                results = self.extract(LEDGER, DATE_RANGE, template, supplement=supplement)
                diagnostics = results["data.pdf"]["pdf_completeness_diagnostics"]
                self.assertEqual(diagnostics["chunk_errors"], [])
                self.assertEqual(diagnostics["added_rows"], 4)
                # R2 and R3 share both template fields. R4 is a real zero,
                # and R6 must be excluded even though the retry returned it.
                self.assert_rows(results, LEDGER[0], LEDGER[2:6])
