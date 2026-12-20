"""Generated documents through a real loopback HTTP server, without a live model."""
import asyncio
import csv
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import socket
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch
from urllib.parse import quote, unquote

from docx import Document
import httpx
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine
import uvicorn

from tests.isolated_runtime import TEST_ROOT, load_test_app, offline_network
from backend import database, local_config


SOURCE_NAMES = ("票据 #50%+1.pdf", "台账 & 复核（甲）.docx", "核对表 [01] + 乙.xlsx")
EXCEL_TEMPLATE = "汇总 #1+税率 50%（样例）.xlsx"
WORD_TEMPLATE = "明细表 甲&乙 #1 %23.docx"


def office_bytes(document):
    out = BytesIO()
    try:
        document.save(out)
        return out.getvalue()
    finally:
        if isinstance(document, Workbook):
            document.close()


def source_xlsx(*, hide_details=False):
    book = Workbook()
    sheet = book.active
    sheet.append(["ID", "Amount", "Checks"])
    sheet.append([None, None, "Units", "Active"])
    for span in ("A1:A2", "B1:B2", "C1:D1"):
        sheet.merge_cells(span)
    for index in range(305):
        sheet.append([f"R{index:03}", "invalid" if index in (9, 239, 304) else index, index, bool(index)])
    private = book.create_sheet("Internal")
    if hide_details:
        sheet.title = "Ledger"
        sheet.sheet_state = "veryHidden"
        book.active = private
    else:
        private.sheet_state = "veryHidden"
    private.append(["ID", "Amount"])
    private.append(["PrivateRow", 333])
    return office_bytes(book)


def source_pdf():
    """Text, an image-only page and a blank page, all generated offline."""
    text = b"BT /F1 12 Tf 20 200 Td (Paper: A001 12 and P002 0) Tj ET"
    image = b"q 300 0 0 300 0 0 cm /Im1 Do Q"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 3 /Kids [3 0 R 6 0 R 9 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(text), text),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] "
        b"/Resources << /XObject << /Im1 7 0 R >> >> /Contents 8 0 R >>",
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Length 1 >>\nstream\n\x80\nendstream",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(image), image),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << >> >>",
    ]
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (number, obj))
    xref = len(data)
    size = len(objects) + 1
    data.extend(b"xref\n0 %d\n0000000000 65535 f \n" % size)
    for pos in offsets:
        data.extend(b"%010d 00000 n \n" % pos)
    data.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n" % (size, xref) + b"%%EOF\n")
    return bytes(data)


def excel_form():
    book = Workbook()
    book.active.title = "Summary"
    book.active["A1"] = "='Data'!$C$3"
    sheet = book.create_sheet("Data")
    sheet.append(["ID", "Amount", "Computed"])
    sheet["C2"] = "=B2*'Rates'!$A$1"
    sheet["A3"], sheet["C3"] = "Total", "=SUM(C2:C2)"
    book.create_sheet("Rates")["A1"] = 2
    return office_bytes(book)


class OfflineAcceptanceTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT, prefix="中文验收 #80% + ")))
        self.history = root / "历史文件 [甲] & 乙"
        self.enterContext(patch.dict(os.environ, {
            "HISTORY_FILE_DIR": str(self.history), "A23_MAX_CONCURRENT_TASKS": "1",
            "A23_RESULT_PAGE_SIZE": "10", "A23_MODEL_MAX_RETRIES": "0",
            "A23_DAILY_REQUEST_BUDGET": "3", "A23_DAILY_TOKEN_BUDGET": "0",
            "A23_STORAGE_RETENTION_DAYS": "30", "PDF_COMPLETENESS_RETRY": "0",
        }))
        self.enterContext(patch.object(local_config, "CONFIG_PATH", root / "settings.json"))
        # Preserve the offline guard for every connection except our one server socket.
        connect = socket.socket.connect
        self.enterContext(offline_network())
        deny = socket.socket.connect
        app = load_test_app().app
        # Match the application's file-backed SQLite pool. Sequential reads
        # should reuse the latest connection and its local data_version.
        self.engine = create_engine(f"sqlite:///{root / 'acceptance.db'}", pool_use_lifo=True,
                                    connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        with self.engine.begin() as db:
            db.exec_driver_sql("PRAGMA auto_vacuum=NONE")
            db.exec_driver_sql("PRAGMA journal_mode=WAL")
        database.initialize_schema(self.engine)
        database.SessionLocal.configure(bind=self.engine)
        self.addCleanup(database.SessionLocal.configure, bind=database.engine)
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        address = listener.getsockname()

        def local_connect(sock, target):
            return (connect if target == address else deny)(sock, target)

        self.enterContext(patch.object(socket.socket, "connect", local_connect))
        self.started, self.resume = Event(), Event()
        self.calls = []
        transport = httpx.HTTPTransport(trust_env=False)
        send = httpx.HTTPTransport.handle_request

        def route(instance, request):
            if instance is transport:
                self.assertEqual((request.url.host, request.url.port), address)
                return send(instance, request)
            return self.model(request)

        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request", route))
        server = uvicorn.Server(uvicorn.Config(
            app, host=address[0], port=address[1], ws="none", access_log=False, log_config=None,
            proxy_headers=False, timeout_graceful_shutdown=8))
        worker = self.enterContext(ThreadPoolExecutor(max_workers=1))
        serving = worker.submit(asyncio.run, server.serve(sockets=[listener]))

        def shutdown():
            self.resume.set()
            server.should_exit = True
            serving.result(timeout=15)

        self.addCleanup(shutdown)
        self.client = self.enterContext(httpx.Client(
            transport=transport, base_url=f"http://{address[0]}:{address[1]}", trust_env=False, timeout=15,
            headers={"Authorization": "Bearer " + os.environ["A23_API_TOKEN"]}))

    def model(self, request):
        """Keep real file readers, prompt assembly, request accounting and SDK decoding."""
        self.assertEqual(request.url.host, "127.0.0.1")
        self.assertEqual(request.url.path, "/v1/chat/completions")
        prompt = json.loads(request.content)["messages"][-1]["content"]
        if "Paper: A001 12 and P002 0" in prompt:
            self.assertNotIn("pdf_ocr", prompt)
            self.assertNotIn("第 2 页", prompt)
            self.calls.append("pdf")
            self.started.set()
            if not self.resume.wait(12):
                raise AssertionError("The test did not release the PDF request.")
            rows = [{"ID": "A001", "Amount": 12}, {"ID": "P002", "Amount": 0}]
        else:
            self.assertIn("Ledger: A001 10 and W002 8", prompt)
            self.calls.append("docx")
            if self.calls.count("docx") == 1:
                raise httpx.ConnectError("simulated transport interruption", request=request)
            rows = [{"ID": "A001", "Amount": 10}, {"ID": "W002", "Amount": 8}]
        return self.model_response(rows)

    @staticmethod
    def model_response(rows):
        return httpx.Response(200, json={
            "id": "offline-demo", "object": "chat.completion", "model": "fixture", "created": 1,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(rows)}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        })

    def api(self, path, *, status=200, method=None, **kwargs):
        method = method or ("POST" if {"files", "data", "json"}.intersection(kwargs) else "GET")
        response = self.client.request(method, path, **kwargs)
        self.assertEqual(response.status_code, status, (path, response.text[:300]))
        return response.json()

    def settle(self, path):
        deadline = time.monotonic() + 40
        while True:
            result = self.api(path)
            if all(job["status"] not in ("uploaded", "queued", "processing")
                   for job in result.get("tasks", [result])):
                return result
            if time.monotonic() > deadline:
                self.fail(f"Waiting for {path} exceeded the local test deadline.")
            time.sleep(0.05)

    def mixed_batch(self):
        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})
        word = Document()
        cell = word.add_table(1, 1).cell(0, 0).add_table(1, 1).cell(0, 0)
        cell.text = "Ledger: A001 10 and W002 8"
        word.add_comment(cell.paragraphs[0].runs[0], text="Internal note", author="Reviewer")
        files = [("files", pair) for pair in zip(SOURCE_NAMES, (source_pdf(), office_bytes(word), source_xlsx()))]
        result = self.api("/llm/parse/batch", files=files)
        self.assertEqual([item["filename"] for item in result["tasks"]], list(SOURCE_NAMES))
        url = "/batches/" + result["batch_id"]
        self.assertTrue(result["recoverable"])
        try:
            self.assertTrue(self.started.wait(15))
            self.assertEqual([job["status"] for job in self.api(url)["tasks"]],
                             ["processing", "queued", "queued"])
            self.assertFalse(self.api("/storage/preview")["database_health"]["can_vacuum"])
            self.api("/storage/vacuum", method="POST", status=409)
        finally:
            self.resume.set()
        first = self.settle(url)
        self.assertEqual([job["status"] for job in first["tasks"]], ["parsed", "error", "parsed"], first)
        pdf, failed, excel = (job["task_id"] for job in first["tasks"])
        self.assertEqual(first["tasks"][1]["error_category"], "network")
        self.assertEqual(first["usage"]["requests"], 2)
        notices = [dict(code="pdf_ocr", total=3, count=1, pages=[2]),
                   dict(code="pdf_empty", total=3, count=1, pages=[3])]
        for suffix in ("", "/page?limit=1"):
            self.assertEqual(self.api(f"/task/{pdf}/result" + suffix)["reading_notices"], notices)
        valid = self.api("/export/json", params={"task_ids": f"{pdf},{failed}"})
        self.assertNotIn("reading_notices", str(valid))
        self.assertEqual([row["ID"] for row in valid["rows"]], ["A001", "P002"])
        self.api(url + "/retry", data={"task_ids": failed})
        retried = self.settle(url)
        self.assertEqual([task["status"] for task in retried["tasks"]], ["parsed"] * 3, retried)
        word = retried["tasks"][1]["task_id"]
        self.assertEqual(self.api(f"/task/{word}/result")["reading_notices"], [{"code": "word_comments"}])
        self.assertNotEqual(word, failed)
        self.assertEqual([task["task_id"] for task in retried["tasks"]], [pdf, word, excel])
        self.assertEqual([task["filename"] for task in retried["tasks"]], list(SOURCE_NAMES))
        self.assertEqual(self.api("/tasks", params={"q": word})["tasks"][0]["retry_of"], failed)
        self.assertEqual(retried["usage"]["requests"], 3)
        self.assertEqual(retried["usage"]["total_tokens"], 14)
        self.api(url + "/retry", data={"task_ids": failed}, status=409)
        return pdf, word, excel

    def check_budget(self):
        usage = self.api("/usage/today")
        self.assertEqual((usage["requests"], usage["blocked_by"]), (3, "requests"))
        extra = self.api("/llm/parse/batch", files={"files": ("extra.pdf", source_pdf())})
        refused = self.settle("/task/" + extra["tasks"][0]["task_id"] + "/result")
        self.assertEqual((refused["status"], refused["error_category"]), ("error", "budget_exceeded"))
        self.assertEqual(refused["usage"]["requests"], 0)
        self.assertEqual(self.calls, ["pdf", "docx", "docx"])

    def check_reviews(self, task):
        result = f"/task/{task}/result"
        preview = self.api(result, headers={"X-A23-Preview": "1"})
        self.assertEqual(preview["columns"], ["ID", "Amount", "Checks / Units", "Checks / Active"])
        self.assertEqual(preview["rows"][0]["Checks / Active"], "False")
        self.assertEqual(preview["result_page"], dict(offset=0, limit=10, total=305, version=0))
        self.assertEqual(preview["reading_notices"], [dict(code="excel_hidden", hidden=0, very_hidden=1)])
        quality = dict(version=0, code="amount", offset=1, limit=2)
        issues = self.api(result + "/quality", json=quality)
        self.assertEqual(issues["total"], 3)
        self.assertEqual([issue["row"] for issue in issues["rows"]], [239, 304])
        path = "/results/revisions"
        remote = dict(task_id=task, version=0, changes=[dict(row=304, field="Amount", value=41)])
        local = dict(task_id=task, version=0, changes=[dict(row=304, field="Amount", value=42),
                                                      dict(row=239, field="Amount", value=12)])
        self.api(path, json={"items": [remote]})
        self.api(path, json={"items": [local]}, status=409)
        self.api(result + "/page?offset=300&version=0", status=409)
        plan, = self.api(path + "/plan", json={"items": [local]})["items"]
        self.assertEqual(plan.pop("conflicts"), [dict(row=304, field="Amount", local=42, server=41)])
        self.assertEqual(plan.pop("skipped_reviews"), 0)
        self.assertEqual(plan["changes"], [local["changes"][1]])
        plan["changes"].append(local["changes"][0])
        plan["review_delta"] = {"confirmed": [239, 304]}
        saved, = self.api(path, json={"items": [plan]})["items"]
        self.assertEqual(saved["revision"]["version"], 2)
        self.assertEqual(self.api(result + "/page?offset=300&version=2")["rows"][-1]["Amount"], 42)
        self.assertEqual(self.api(result + "/quality", json={**quality, "version": 2})["total"], 1)
        rollback = dict(task_id=task, version=2, target_version=1)
        reverted, = self.api("/results/rollback", json={"items": [rollback]})["items"]
        self.assertEqual(reverted["revision"]["version"], 3)
        current = self.api(result + "/page?offset=300&version=3")
        self.assertEqual(current["rows"][-1]["Amount"], 41)
        self.assertEqual(self.api(result + "/quality", json={**quality, "version": 3})["total"], 2)
        self.assertEqual(self.api(result + "?original=true")["rows"][-1]["Amount"], "invalid")

    def check_duplicates(self, pdf, word):
        url = "/results/duplicates/"
        items = [dict(task_id=key, version=0) for key in (pdf, word)]
        # Different amounts produce a group only when the selected key is ID.
        self.assertEqual(self.api(url + "groups", json={"items": items})["total"], 0)
        selection = dict(items=items, fields=["ID"])
        groups = self.api(url + "groups", json=selection)
        self.assertEqual((groups["total"], groups["rows"], groups["revision"]), (1, 2, 0))
        self.assertEqual(groups["groups"], [dict(group=0, size=2, task_id=pdf, row=0, kept=0, ignored=0)])
        scope = dict(selection, snapshot=groups["snapshot"])
        group = dict(scope, group=0)
        page = dict(group, offset=1, limit=1)
        detail = self.api(url + "detail", json=page)
        self.assertEqual(detail["total"], 2)
        self.assertEqual(detail["first"]["task_id"], pdf)
        second, = detail["rows"]
        self.assertEqual((second["task_id"], second["index"], second["status"]), (word, 1, "pending"))
        amount = detail["columns"].index("Amount")
        self.assertEqual((detail["first"]["values"][amount], second["values"][amount]), ("12", "10"))
        decisions = dict(group, revision=0, changes=[dict(index=0, status="keep"), dict(index=1, status="ignore")])
        saved = self.api(url + "decide", json=decisions)
        self.assertEqual((saved["revision"], saved["kept"], saved["ignored"]), (1, 1, 1))
        self.api(url + "decide", json=decisions, status=409)
        refreshed = self.api(url + "detail", json=page)
        self.assertEqual((refreshed["first"]["status"], refreshed["rows"][0]["status"]), ("keep", "ignore"))
        records = [dict(group=1, task=1, row=1, status="keep"), dict(group=1, task=2, row=1, status="ignore")]
        for output in ("json", "csv"):
            report = self.client.post(url + "export", json=dict(scope, revision=1, format=output))
            report.raise_for_status()
            self.assertIn("attachment", report.headers["content-disposition"])
            self.assertIn("no-store", report.headers["cache-control"])
            for private in (pdf, word, "A001", *SOURCE_NAMES):
                self.assertNotIn(private, report.text)
            if output == "json":
                self.assertEqual(report.json()["records"], records)
                self.assertEqual(report.json()["summary"]["pending"], 0)
            else:
                summary, *rows = csv.DictReader(StringIO(report.content.decode("utf-8-sig")))
                self.assertEqual(summary["pending"], "0")
                self.assertEqual([{key: item[key] for key in records[0]} for item in rows],
                                 [{key: str(value) for key, value in item.items()} for item in records])
        return selection

    def downloaded_file(self, result, template_name):
        # A literal "%23" must survive as three characters, distinct from "#".
        url = result["download_url"]
        name = unquote(url.removeprefix("/download/"))
        self.assertTrue(name.endswith("_" + template_name), name)
        self.assertEqual(url, "/download/" + quote(name, safe=""))
        response = self.client.get(url).raise_for_status()
        headers = Message()
        headers["Content-Disposition"] = response.headers["content-disposition"]
        self.assertEqual(headers.get_filename(), name)
        path = self.history / name
        self.assertEqual(response.content, path.read_bytes())
        source = self.api("/document/edit/source", params={"filename": name})
        self.assertEqual((source["filename"], source["download_url"]), (name, url))
        return path

    def check_templates(self, pdf, word):
        form = {"task_ids": f"{pdf},{word}", "sheet_name": "Data"}
        files = {"template_file": (EXCEL_TEMPLATE, excel_form())}
        preview = self.api("/autofill/preview", data=form, files=files)
        self.assertEqual(preview["sheets"], ["Summary", "Data", "Rates"])
        self.assertEqual(preview["sheet_name"], "Data")
        filled = self.api("/autofill/batch", data=form, files=files)
        self.assertEqual(filled["fill_summary"]["written_rows"], 4)
        excel_path = self.downloaded_file(filled, EXCEL_TEMPLATE)
        expected = [("A001", 12), ("P002", 0), ("A001", 10), ("W002", 8)]
        book = load_workbook(BytesIO(excel_path.read_bytes()))
        try:
            self.assertEqual(book["Summary"]["A1"].value, "='Data'!$C$6")
            self.assertEqual(list(book["Data"].values)[1:-1],
                             [(key, amount, f"=B{i}*'Rates'!$A$1") for i, (key, amount) in enumerate(expected, 2)])
            self.assertEqual(book["Data"]["C6"].value, "=SUM(C2:C5)")
        finally:
            book.close()
        document = Document()
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).text, table.cell(0, 1).text = "ID", "Amount"
        output = self.api("/autofill/batch", data={"task_ids": form["task_ids"]},
                          files={"template_file": (WORD_TEMPLATE, office_bytes(document))})
        word_path = self.downloaded_file(output, WORD_TEMPLATE)
        rows = Document(BytesIO(word_path.read_bytes())).tables[0].rows
        self.assertEqual([tuple(c.text for c in row.cells) for row in rows[1:]],
                         [(key, str(amount)) for key, amount in expected])
        return excel_path, word_path

    def check_template_cleanup(self):
        # Use the real upload and parse queue. This workbook needs no model requests.
        book = Workbook()
        book.active.append(["ID", "Amount"])
        book.active.append(["示例 + 甲", 0])
        files = [("files", ("待提取 #1 & 50%.xlsx", office_bytes(book))),
                 ("template_file", (EXCEL_TEMPLATE, excel_form()))]
        task, = self.api("/llm/parse/batch", data={"sheet_name": "Data"}, files=files)["tasks"]
        result = self.settle(f"/task/{task['task_id']}/result")
        self.assertEqual(result["rows"], [{"ID": "示例 + 甲", "Amount": "0"}])
        self.assertEqual(result["template_headers"], ["ID", "Amount", "Computed"])
        # Cleanup follows the terminal task write. Wait for the worker's finally block.
        deadline = time.monotonic() + 5
        while any(self.history.glob("batch_template_*")):
            if time.monotonic() > deadline:
                self.fail("The parsing template was left behind.")
            time.sleep(0.05)
        self.assertEqual(self.calls, ["pdf", "docx", "docx"])

    def check_storage(self, excel, excel_output, word_output):
        listing = self.api("/test_file")
        self.assertEqual(listing["directory"], self.history.name)
        names = {item["filename"] for item in listing["files"]}
        self.assertTrue({excel_output.name, word_output.name}.issubset(names))
        self.assertFalse(any(path.name.startswith((".word-", ".a23-write-")) for path in self.history.iterdir()))
        # Neither Unicode names nor literal URL punctuation grant access to sibling files.
        outside = self.history.parent / WORD_TEMPLATE
        outside.write_bytes(word_output.read_bytes())
        for prefix in ("../", "..\\"):
            payload = {"filename": prefix + outside.name}
            self.api("/document/edit/source", params=payload, status=400)
            self.api("/test_file/delete", json=payload, status=400)
        self.assertEqual(outside.read_bytes(), word_output.read_bytes())
        edited = self.api("/table/edit/save", json={"html": "<table><tr><td>Fixture</td></tr></table>"})
        expired = self.history / edited["filename"]
        orphan = self.history / ("batch_template_c0ffee12_" + EXCEL_TEMPLATE)
        orphan.write_bytes(excel_form())
        protected = self.history / f"{excel}_{SOURCE_NAMES[2]}"
        old = time.time() - 45 * 86400
        for path in (expired, excel_output, orphan, protected):
            os.utime(path, (old, old))
        preview = self.api("/storage/preview")
        self.assertCountEqual([file["name"] for file in preview["candidates"]],
                              [expired.name, excel_output.name, orphan.name])
        token = {"token": preview["token"]}
        cleanup = self.api("/storage/cleanup", json=token)
        self.assertEqual((cleanup["deleted"], cleanup["failed"]), (3, 0))
        for path in (expired, excel_output, orphan):
            self.assertFalse(path.exists())
        self.assertTrue(protected.is_file())
        self.assertEqual(outside.read_bytes(), word_output.read_bytes())
        self.api("/storage/cleanup", json=token, status=409)
        # Generate reclaimable space purely in this disposable SQLite database.
        with self.engine.begin() as db:
            db.exec_driver_sql("CREATE TABLE disposable (data BLOB)")
            db.exec_driver_sql("INSERT INTO disposable VALUES (zeroblob(524288))")
            db.exec_driver_sql("DROP TABLE disposable")
        compact = self.api("/storage/vacuum", method="POST")
        self.assertGreater(compact["vacuum"]["reclaimed_bytes"], 0)
        self.assertEqual(compact["database_health"]["freelist_count"], 0)
        audit = self.api("/storage/preview")["recent_cleanups"]
        self.assertEqual([event["action"] for event in audit[:2]], ["vacuum", "cleanup"])
        result = self.api(f"/task/{excel}/result/page?offset=300&version=3")
        self.assertEqual(result["rows"][-1]["Amount"], 41)
        with self.engine.connect() as db:
            self.assertEqual(db.exec_driver_sql("PRAGMA quick_check").scalar_one(), "ok")

    def test_pdf_continuation_through_prompt_paging_provenance_and_export(self):
        from tests.test_pdf_golden import EXPECTED, FIRST, SCAN, grid, pdf_bytes
        from tests.test_pdf_margins import label

        unruled = b"".join(label(value, x, y) for y in (230, 200, 170)
                          for value, x in (("West", 30), ("Office", 150), ("Report", 280)))
        pages = [grid(FIRST), grid([
            ("A102", "East", "-3.50", "2026-04-11"),
            FIRST[0],  # A repeated heading after the headerless first record.
            ("A103", "North", "0", "2026-04-12"),
        ]), grid([("City", "Store", "Region", "Phone"), ("London", "HQ", "West", "123")]), SCAN,
            unruled + label("Inter-", 24, 34), label("national", 24, 282)]
        ledger = pdf_bytes(*(label("Audit copy", 20, 308) + body + b"\n" + label(f"Page {i} of 6", 215, 7)
                             for i, body in enumerate(pages, 1)))
        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})
        echoed = [*EXPECTED[:3], dict(zip(FIRST[0], FIRST[0])), EXPECTED[3]]
        with patch.object(self, "model", return_value=self.model_response(echoed)) as model:
            batch = self.api("/llm/parse/batch", files={"files": ("跨页账本.pdf", ledger)})
            task = batch["tasks"][0]["task_id"]
            url = f"/task/{task}/result"
            result = self.settle(url)
        self.assertEqual(result["status"], "parsed")
        model.assert_called_once()
        prompt = json.loads(model.call_args.args[0].content)["messages"][-1]["content"]
        self.assertIn("A102 | East | -3.50 | 2026-04-11", prompt)
        self.assertEqual(prompt.count("Code | Region | Amount | Date"), 1)
        self.assertNotIn("pdf_table_uncertain", prompt)
        for marker in ("Audit copy", "Page 2 of 6", "pdf_borderless", "pdf_split_row", "International"):
            self.assertNotIn(marker, prompt)
        for marker in ("Office", "Inter-", "national"):
            self.assertIn(marker, prompt)
        self.assertEqual(result["rows"], EXPECTED)
        traces = {item["field"]: item["source_selector"] for item in result["trace_items"]
                  if item["row_index"] == 2}
        self.assertEqual(traces, {name: f"pdf:p2:t1:r1:c{i}" for i, name in enumerate(EXPECTED[2], 1)})
        page = self.api(url + "/page?offset=2&limit=2&version=0")
        self.assertEqual(page["rows"], EXPECTED[2:])
        for response in (result, page):
            self.assertCountEqual(response["reading_notices"], [
                dict(code="pdf_table_uncertain", pages=[3], count=1, total=6),
                dict(code="pdf_ocr", pages=[4], count=1, total=6),
                dict(code="pdf_borderless", pages=[5], count=1, total=6),
                dict(code="pdf_split_row", pages=[6], count=1, total=6),
            ])
        self.assertEqual(self.api(f"/export/json?task_id={task}"),
                         {"columns": list(EXPECTED[0]), "rows": EXPECTED})

    def test_pdf_layout_order_and_notices_through_model_preview_and_export(self):
        from tests.test_pdf_columns import LEDGER, LEFT, RIGHT, layout_pdf

        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})
        rows = [dict(zip(LEDGER[0], row, strict=True)) for row in LEDGER[1:]]
        with patch.object(self, "model", return_value=self.model_response(rows)) as model:
            batch = self.api("/llm/parse/batch", files={"files": ("双栏与混排.pdf", layout_pdf())})
            task = batch["tasks"][0]["task_id"]
            url = f"/task/{task}/result"
            result = self.settle(url)
        self.assertEqual(result["status"], "parsed")
        model.assert_called_once()
        prompt = json.loads(model.call_args.args[0].content)["messages"][-1]["content"]
        first = prompt.split("[--- 第 2 页", 1)[0]
        positions = [first.index(line) for line in LEFT + RIGHT]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("A101 | 西安 | 80", prompt)
        codes = ["pdf_columns", "pdf_columns_uncertain", "pdf_rotation", "pdf_dense_table"]
        for code in codes:
            self.assertNotIn(code, prompt)
        for response in (result, self.api(url + "/page?offset=1&limit=1&version=0")):
            self.assertCountEqual(response["reading_notices"], [
                dict(code=code, total=4, count=1, pages=[i]) for i, code in enumerate(codes, 1)])
        self.assertEqual(self.api(f"/export/json?task_id={task}"),
                         {"columns": list(LEDGER[0]), "rows": rows})

    def test_pdf_spanning_heading_and_merged_labels_survive_preview_and_export(self):
        from tests.test_pdf_captions import title
        from tests.test_pdf_columns import LEFT, RIGHT, columns
        from tests.test_pdf_golden import pdf_bytes, grid
        from tests.test_pdf_headers import FIELDS, DATA, MORE, merged
        from tests.test_pdf_margins import label

        heading = "Freight and Passenger Reports"
        document = pdf_bytes(title(heading, 280) + columns(), merged(), merged(MORE[:1]),
                             grid(MORE[1:]) + b"\n" + label("Note: Local amounts", 26, 260),
                             label("Figure 3: Dispatch", 30, 110))
        rows = [dict(zip(FIELDS, values, strict=True)) for values in DATA + MORE]
        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})
        with patch.object(self, "model", return_value=self.model_response(rows)) as model:
            batch = self.api("/llm/parse/batch", files={"files": ("标题与表注.pdf", document)})
            task = batch["tasks"][0]["task_id"]
            url = f"/task/{task}/result"
            result = self.settle(url)
        self.assertEqual(result["status"], "parsed")
        model.assert_called_once()
        prompt = json.loads(model.call_args.args[0].content)["messages"][-1]["content"]
        positions = [prompt.index(line) for line in [heading, *LEFT, *RIGHT, " | ".join(FIELDS),
                                                     "Note: Local amounts", "Figure 3: Dispatch"]]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(prompt.count(" | ".join(FIELDS)), 1)
        notices = {"pdf_spanning_title": [1], "pdf_columns": [1], "pdf_multilevel_header": [2, 3],
                   "pdf_table_caption": [4], "pdf_figure_caption": [5]}
        for code in notices:
            self.assertNotIn(code, prompt)
        page = self.api(url + "/page?offset=2&limit=2&version=0")
        for response in (result, page):
            self.assertCountEqual(response["reading_notices"], [
                dict(code=code, pages=pages, count=len(pages), total=5) for code, pages in notices.items()])
        self.assertEqual(page["rows"], rows[2:])
        tax = [t["source_selector"] for t in result["trace_items"] if t["field"] == "Sales / Tax"]
        self.assertEqual(tax, [f"pdf:p{p}:t1:r{r}:c3" for p, r in [(2, 3), (2, 4), (3, 3), (4, 1)]])
        self.assertEqual(self.api(f"/export/json?task_id={task}"), {"columns": FIELDS, "rows": rows})

    def test_pdf_merged_groups_and_repeated_leaf_headers_over_http(self):
        from tests.test_pdf_spans import EXPECTED, FIELDS, LEAVES, span_pdf

        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})
        with patch.object(self, "model", return_value=self.model_response(EXPECTED)) as model:
            batch = self.api("/llm/parse/batch", files={"files": ("续表与分组.pdf", span_pdf())})
            task = batch["tasks"][0]["task_id"]
            url = f"/task/{task}/result"
            result = self.settle(url)
        self.assertEqual(result["status"], "parsed")
        model.assert_called_once()
        prompt = json.loads(model.call_args.args[0].content)["messages"][-1]["content"]
        self.assertEqual(prompt.count(" | ".join(FIELDS)), 1)
        self.assertNotIn(" | ".join(LEAVES), prompt)
        self.assertIn("B101 | 12 | 2 | North", prompt)
        self.assertNotIn("B105 | 18", prompt)
        notices = {"pdf_multilevel_header": [1, 3], "pdf_header_inherited": [2],
                   "pdf_rowspan": [1], "pdf_rowspan_uncertain": [3]}
        page = self.api(url + "/page?offset=1&limit=2&version=0")
        for response in (result, page):
            self.assertCountEqual(response["reading_notices"], [
                dict(code=code, pages=pages, count=len(pages), total=3) for code, pages in notices.items()])
        self.assertEqual(page["rows"], EXPECTED[1:3])
        self.assertEqual(result["rows"], EXPECTED)
        locations = [t["source_selector"] for t in result["trace_items"] if t["field"] == "Region"]
        self.assertEqual(locations, [f"pdf:p{p}:t1:r{r}:c4" for p, r in
                                     [(1, 3), (1, 3), (2, 2), (2, 3), (3, 3), (3, 4)]])
        self.assertEqual(self.api(f"/export/json?task_id={task}"), {"columns": FIELDS, "rows": EXPECTED})

    def test_changed_pdf_headers_and_subtotals_are_independent_over_http(self):
        from tests.test_pdf_spans import changed_pdf, CHANGED_FIELDS, CHANGED_ROWS, FIELDS, RENAMED

        rows = [{key: row.get(key, "") for key in CHANGED_FIELDS} for row in CHANGED_ROWS]
        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})
        with patch.object(self, "model", return_value=self.model_response(rows)) as model:
            batch = self.api("/llm/parse/batch", files={"files": ("层级变化.pdf", changed_pdf())})
            task = batch["tasks"][0]["task_id"]
            url = f"/task/{task}/result"
            result = self.settle(url)
        self.assertEqual(result["status"], "parsed")
        model.assert_called_once()
        prompt = json.loads(model.call_args.args[0].content)["messages"][-1]["content"]
        self.assertEqual(prompt.count(" | ".join(FIELDS)), 2)
        self.assertEqual(prompt.count(" | ".join(RENAMED)), 1)
        self.assertNotIn("Level 2 Summary | 24 | 7 | East", prompt)
        page = self.api(url + "/page?offset=3&limit=2&version=0")
        notices = {"pdf_multilevel_header": [1], "pdf_header_changed": [2, 3], "pdf_rowspan_uncertain": [2]}
        for response in (result, page):
            self.assertCountEqual(response["reading_notices"], [
                dict(code=code, pages=pages, count=len(pages), total=3) for code, pages in notices.items()])
        self.assertEqual(page["rows"], rows[3:])
        self.assertEqual(self.api(f"/export/json?task_id={task}"), {"columns": CHANGED_FIELDS, "rows": rows})

    def test_office_formats_and_word_annotations_through_batch_and_download(self):
        from tests.test_excel_formats import formatted_workbook, formatted_template, EXPECTED_ROWS, EXPECTED_COLUMNS
        from tests.test_word_notes import noted_ledger, LEDGER_ROWS

        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})
        files = [("files", ("带脚注.docx", noted_ledger())), ("files", ("结算.xlsx", formatted_workbook()))]
        with patch.object(self, "model", return_value=self.model_response(LEDGER_ROWS)) as model:
            batch = self.api("/llm/parse/batch", files=files)
            settled = self.settle("/batches/" + batch["batch_id"])
        self.assertEqual([t["status"] for t in settled["tasks"]], ["parsed", "parsed"])
        word, excel = [t["task_id"] for t in settled["tasks"]]
        model.assert_called_once()
        prompt = json.loads(model.call_args.args[0].content)["messages"][-1]["content"]
        self.assertEqual(prompt.count("ID | Amount"), 1)
        self.assertIn("W001 | 12.50\nW002 | 0", prompt)
        self.assertNotIn("private-", prompt)
        page = self.api(f"/task/{word}/result/page?offset=1&limit=1&version=0")
        self.assertEqual(page["rows"], LEDGER_ROWS[1:])
        self.assertCountEqual(page["reading_notices"], [
            dict(code=c) for c in ("word_comments", "word_notes", "word_repeated_header")])
        self.assertEqual(self.api(f"/export/json?task_id={word}")["rows"], LEDGER_ROWS)
        self.assertEqual(self.api(f"/export/json?task_id={excel}"),
                         {"columns": EXPECTED_COLUMNS, "rows": EXPECTED_ROWS})
        output = self.api("/autofill", data={"task_id": excel},
                          files={"template_file": (EXCEL_TEMPLATE, formatted_template())})
        path = self.downloaded_file(output, EXCEL_TEMPLATE)
        book = load_workbook(BytesIO(path.read_bytes()))
        try:
            self.assertEqual(list(book.active.values)[1:], [
                tuple(row[k] or None for k in EXPECTED_COLUMNS) for row in EXPECTED_ROWS])
        finally:
            book.close()

    def test_generated_files_end_to_end(self):
        pdf, word, excel = self.mixed_batch()
        self.check_budget()
        self.check_reviews(excel)
        selection = self.check_duplicates(pdf, word)
        # Ignoring a duplicate is a review decision, not a deletion from template output.
        excel_output, word_output = self.check_templates(pdf, word)
        self.check_template_cleanup()
        self.check_storage(excel, excel_output, word_output)
        groups = self.api("/results/duplicates/groups", json=selection)
        self.assertEqual((groups["revision"], groups["kept"], groups["ignored"]), (1, 1, 1))
