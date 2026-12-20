"""Synthetic orders, contracts, invoices and credit notes over authenticated loopback HTTP."""
import csv
from decimal import Decimal
from io import BytesIO, StringIO
import json
import os
import unittest
from unittest.mock import patch

from docx import Document
from openpyxl import Workbook, load_workbook

from tests import test_offline_acceptance as acceptance
from tests.isolated_runtime import load_test_app, offline_network
from tests.test_pdf_golden import grid, pdf_bytes


COLUMNS = ("Order ID", "Item code", "Amount", "Rate")
TARGETS = ("订单号", "产品编号", "金额", "Rate")
USD = '"$"#,##0.00;[Red]("$"#,##0.00)'
RATE = '0.00%;(0.00%)'
# Fixed business ledger, in canonical order. Source tables deliberately disagree
# about column order. Only the first line matches across all three documents.
PURCHASE = (("PO-17", "0007", "$1,234.50", "12.50%"), ("PO-17", "0008", "($12.50)", "(2.50%)"))
CONTRACT = (("PO-17", "0007", "1,2x4.50", "12.50%"), ("PO-18", "0007", "0.00", "0.00%"))
INVOICE = (("PO-17", "0007", 1234.5, 0.125), ("PO-19", "0009", -45.75, 0))
EXPECTED = [dict(zip(COLUMNS, row, strict=True)) for row in (*PURCHASE, *CONTRACT, *INVOICE)]

LEDGER = ("Contract No", "Installment", "Currency", "Net Amount", "Tax Amount", "Gross Amount")
PAYMENTS = ("合同号", "期次", "币种", "未税金额", "税额", "含税金额")
PLAN = (("CT-7", "01", "CNY", "100", "13", "113"),
        ("CT-7", "02", "CNY", "100", "13", "113"),
        ("CT-7", "03", "CNY", "0.1", "0.01", "0.11"))
SCHEDULE = (("CT-7", "01", "USD", "100", "13", "113"),
            PLAN[0],
            ("CT-7", "02", "CNY", "(100)", "(13)", "(113)"),
            ("CT-7", "03", "CNY", "0.1", "0.01", "0.12"))  # One deliberate cent error.
RECEIPTS = (("CT-7", "01", "EUR", 100, 13, 113),
            ("CT-7", "01", "CNY", -100, -13, -113),
            ("CT-7", "02", "EUR", 100, 13, 113))


def purchase():
    book = Workbook()
    sheet = book.active
    sheet.append(COLUMNS)
    sheet.append(["PO-17", 7, 1234.5, 0.125])
    sheet.append(["PO-17", 8, -12.5, -0.025])
    for cells in sheet.iter_rows(min_row=2, min_col=2):
        for cell, mask in zip(cells, ("0000", USD, RATE), strict=True):
            cell.number_format = mask
    return acceptance.office_bytes(book)


def word_table(rows):
    document = Document()
    table = document.add_table(rows=len(rows), cols=len(rows[0]))
    for record, row in zip(rows, table.rows, strict=True):
        for value, cell in zip(record, row.cells, strict=True):
            cell.text = value
    return acceptance.office_bytes(document)


def settlement_form():
    book = Workbook()
    book.active.title = "汇总"
    book.active["A1"] = "='采购明细'!$E$3"
    sheet = book.create_sheet("采购明细")
    sheet.append([*TARGETS, "含税金额"])
    sheet["C2"].number_format = sheet["E2"].number_format = USD
    sheet["D2"].number_format = RATE
    sheet["E2"] = "=C2*(1+D2)*'参数'!$A$1"
    sheet["A3"], sheet["E3"] = "合计", "=SUM(E2:E2)"
    book.create_sheet("参数")["A1"] = 1
    return acceptance.office_bytes(book)


class BusinessBenchmarkTests(unittest.TestCase):
    api = acceptance.OfflineAcceptanceTests.api
    settle = acceptance.OfflineAcceptanceTests.settle
    downloaded_file = acceptance.OfflineAcceptanceTests.downloaded_file

    def start_service(self):
        acceptance.OfflineAcceptanceTests.setUp(self)
        self.api("/llm/config/save", json={"provider": "lmstudio", "model": "fixture",
                                           "base_url": "http://127.0.0.1:1234/v1"})

    def model(self, request):
        """Check every source cell in the actual prompt before simulating the model."""
        self.assertEqual((request.url.host, request.url.path), ("127.0.0.1", "/v1/chat/completions"))
        prompt = json.loads(request.content)["messages"][-1]["content"]
        if "CT-7" in prompt:
            records = SCHEDULE if "USD" in prompt else RECEIPTS
            self.calls.append("contract" if records is SCHEDULE else "invoice")
            for row in (LEDGER, *records):
                self.assertIn(" | ".join(map(str, row)), prompt)
            return acceptance.OfflineAcceptanceTests.model_response(
                [dict(zip(LEDGER, row, strict=True)) for row in records])
        if "PO-18" in prompt:
            order, records = (2, 0, 3, 1), CONTRACT
        else:
            order, records = (1, 3, 0, 2), INVOICE
        self.calls.append(order)
        for row in (COLUMNS, *records):
            self.assertIn(" | ".join(str(row[i]) for i in order), prompt)
        return acceptance.OfflineAcceptanceTests.model_response(
            [{COLUMNS[i]: row[i] for i in order} for row in records])

    def test_pdf_supplement_keeps_debits_credits_and_numeric_zero(self):
        self.enterContext(offline_network())
        load_test_app()
        from backend.embedded import pdf_backend as pdf

        original = {"Order ID": "PO-17", "Amount": 1234.5, "Rate": 0}
        credit = {**original, "Amount": -1234.5}
        reversal = {"Order ID": "PO-18", "Amount": "(1,234.50)", "Rate": "0.00%"}
        debit = {**reversal, "Amount": "1,234.50"}
        current = {"mode": "rows", "columns": list(original), "rows": [original, debit]}
        pages = [{"page": 1, "text": "PO-17 1234.5 0  PO-17 -1234.5 0  PO-18 1,234.50 0.00%  PO-18 (1,234.50) 0.00%"}]
        self.enterContext(patch.dict(os.environ, PDF_COMPLETENESS_RETRY="1", PDF_COMPLETENESS_ALWAYS="1"))
        self.enterContext(patch.object(pdf, "pdf__extract_pdf_pages_for_completeness", return_value=pages))
        response = json.dumps([original, credit, debit, reversal, credit])
        self.enterContext(patch.object(pdf, "pdf__analyze_pdf_text_chunk_with_openai_sdk", return_value=response))
        result = pdf.pdf_maybe_improve_pdf_completeness("invoice.pdf", "invoice.pdf", "offline", "", [], {}, current)
        self.assertEqual(result["rows"], [original, debit, credit, reversal])
        self.assertEqual(result["pdf_completeness_diagnostics"]["added_rows"], 2)
        self.assertEqual(current["rows"], [original, debit])
        raw = {"ref": "0007", "zero": 0, "negative": -12.5, "long": 123456789012345678, "missing": None}
        self.assertEqual(pdf.pdf_detect_structured_rows([raw], "invoice.pdf")["rows"],
                         [{**raw, "long": "123456789012345678", "missing": ""}])

    def test_business_fields_across_extraction_review_and_download(self):
        self.start_service()
        contract = word_table([("Amount", "Order ID", "Rate", "Item code"),
                               ("1,2x4.50", "PO-17", "12.50%", "0007"),
                               ("0.00", "PO-18", "0.00%", "0007")])
        invoice = pdf_bytes(grid([("Item code", "Rate", "Order ID", "Amount"),
                                  ("0007", "0.125", "PO-17", "1234.5"),
                                  ("0009", "0", "PO-19", "-45.75")]))
        files = [("files", ("采购明细.xlsx", purchase())), ("files", ("采购合同.docx", contract)),
                 ("files", ("结算发票.pdf", invoice))]
        batch = self.api("/llm/parse/batch", files=files)
        done = self.settle("/batches/" + batch["batch_id"])
        self.assertEqual([t["status"] for t in done["tasks"]], ["parsed"] * 3, done)
        self.assertCountEqual(self.calls, [(2, 0, 3, 1), (1, 3, 0, 2)])
        ids = [t["task_id"] for t in done["tasks"]]
        rules = [dict(type="range", column="Rate", min=-0.025, max=0.125),
                 dict(type="range", column="Amount", min=-45.75, max=1234.5)]
        for index, task in enumerate(ids):
            path = f"/task/{task}/result"
            result = self.api(path)
            self.assertCountEqual(result["columns"], COLUMNS)
            self.assertEqual(result["rows"], EXPECTED[2 * index:2 * index + 2])
            if index == 2:
                traced = {(item["row_index"], item["field"]): item["source_selector"]
                          for item in result["trace_items"]}
                self.assertEqual(traced, {(i, key): f"pdf:p1:t1:r{i + 2}:c{col}"
                                          for i in range(2) for key, col in zip(COLUMNS, (3, 1, 4, 2), strict=True)})
            page = self.api(path + "/page?version=0&offset=1&limit=1")
            self.assertEqual(page["rows"], [EXPECTED[2 * index + 1]])
            review = self.api(path + "/quality", json=dict(version=0, rules=rules))
            self.assertEqual([r["row"] for r in review["rows"]], [0] if index == 1 else [], review)

        old = self.duplicates(ids, 0, EXPECTED)
        contract_path = f"/task/{ids[1]}/result"
        self.assertEqual(self.api(contract_path + "/quality", json=dict(version=0, code="amount"))["total"], 1)
        patch = dict(task_id=ids[1], version=0, changes=[dict(row=0, field="Amount", value=1234.5)],
                     review_delta={"confirmed": [0]})
        saved, = self.api("/results/revisions", json={"items": [patch]})["items"]
        self.assertEqual(saved["revision"]["version"], 1)
        self.assertEqual(self.api(contract_path + "?original=true")["rows"], EXPECTED[2:4])
        review = self.api(contract_path + "/quality", json=dict(version=1, rules=rules))
        self.assertEqual((review["pending"], review["confirmed"]), (0, 1), review)
        current = [*EXPECTED]
        current[2] = {**current[2], "Amount": 1234.5}
        self.api("/results/duplicates/detail", json=old, status=409)
        group = self.duplicates(ids, 1, current)
        self.assertNotEqual(old["snapshot"], group["snapshot"])
        saved = self.api("/results/duplicates/decide", json=dict(
            group, revision=0, changes=[dict(index=i, status="keep" if i == 0 else "ignore") for i in range(3)]))
        self.assertEqual((saved["kept"], saved["ignored"]), (1, 2))

        # Decisions mark a group for review. They must not silently drop business rows.
        params = {"task_ids": ",".join(ids)}
        self.assertEqual(self.api("/export/json", params=params), {"columns": list(COLUMNS), "rows": current})
        csv_file = self.client.get("/export/csv", params=params).raise_for_status()
        self.assertEqual(list(csv.DictReader(StringIO(csv_file.content.decode("utf-8-sig")))),
                         [{key: str(value) for key, value in row.items()} for row in current])
        excel = self.client.get("/export/excel/batch", params=params).raise_for_status()
        book = load_workbook(BytesIO(excel.content))
        try:
            self.assertEqual(list(book.active.values),
                             [COLUMNS, *(tuple(row[k] for k in COLUMNS) for row in current)])
        finally:
            book.close()
        self.check_templates(params, current)

    def test_installments_tax_credits_and_three_currencies_over_http(self):
        self.start_service()
        book = Workbook()
        book.active.append(LEDGER)
        for i, amounts in enumerate(((100, 13, 113), (100, 13, 113), (0.1, 0.01, 0.11)), 1):
            book.active.append(["CT-7", i, "CNY", *amounts])
            book.active.cell(i + 1, 2).number_format = "00"
        # Fit six physical columns on the narrow synthetic page.
        rows = [tuple(map(str, row)) for row in (LEDGER, *RECEIPTS)]
        invoice = pdf_bytes(b"q 0.68 0 0 1 0 0 cm\n" + grid(rows) + b"\nQ")
        batch = self.api("/llm/parse/batch", files=[
            ("files", ("分期计划.xlsx", acceptance.office_bytes(book))),
            ("files", ("合同付款.docx", word_table([LEDGER, *SCHEDULE]))),
            ("files", ("发票与红冲.pdf", invoice))])
        done = self.settle("/batches/" + batch["batch_id"])
        self.assertEqual([job["status"] for job in done["tasks"]], ["parsed"] * 3, done)
        self.assertCountEqual(self.calls, ["contract", "invoice"])
        tasks = [job["task_id"] for job in done["tasks"]]
        items = [dict(task_id=t, version=0) for t in tasks]
        expected = [dict(zip(LEDGER, row, strict=True)) for row in (*PLAN, *SCHEDULE, *RECEIPTS)]
        rules = [dict(type="sum", column="Gross Amount", parts=["Net Amount", "Tax Amount"])]
        for i, (task, records) in enumerate(zip(tasks, (PLAN, SCHEDULE, RECEIPTS), strict=True)):
            path = f"/task/{task}/result"
            self.assertEqual(self.api(path)["rows"], [dict(zip(LEDGER, r, strict=True)) for r in records])
            self.assertEqual(self.api(path + "/quality", json=dict(version=0, code="duplicate"))["total"], 0)
            issues = self.api(path + "/quality", json=dict(version=0, rules=rules))
            self.assertEqual([r["row"] for r in issues["rows"]], [3] if i == 1 else [], issues)

        # The same gross figure occurs for USD, EUR, another installment
        # and both signed credits. Only the two CNY debits for 01 match.
        key = ["Contract No", "Installment", "Gross Amount"]
        url = "/results/duplicates/"
        for fields in ([], key, [*key, "Currency"]):
            query = dict(items=items, fields=fields)
            reply = self.api(url + "groups", json=query)
            self.assertEqual((reply["total"], reply["rows"]), (1, 2), fields)
            detail = self.api(url + "detail", json=dict(query, snapshot=reply["snapshot"], group=0))
            self.assertEqual([(r["task_id"], r["row"]) for r in detail["rows"]], [(tasks[0], 0), (tasks[1], 1)])

        fix = dict(items[1], changes=[dict(row=3, field="Gross Amount", value="0.11")],
                   review_delta={"confirmed": [3]})
        saved, = self.api("/results/revisions", json={"items": [fix]})["items"]
        items[1]["version"] = saved["revision"]["version"]
        expected[6]["Gross Amount"] = "0.11"
        check = self.api(f"/task/{tasks[1]}/result/quality", json=dict(version=1, rules=rules, code="business"))
        self.assertEqual(check["total"], 0)
        matches = self.api(url + "groups", json=dict(items=items, fields=key))
        self.assertEqual((matches["total"], matches["rows"]), (2, 4))
        params = {"task_ids": ",".join(tasks)}
        self.assertEqual(self.api("/export/json", params=params), dict(columns=list(LEDGER), rows=expected))
        csv_file = self.client.get("/export/csv", params=params).raise_for_status()
        self.assertEqual(list(csv.DictReader(StringIO(csv_file.content.decode("utf-8-sig")))),
                         [{key: str(value) for key, value in row.items()} for row in expected])
        self.check_settlements(params, expected)

        # The target omits Currency. It must not relabel the whole batch as USD.
        wrong = Workbook()
        wrong.active.append(["合同号", "含税金额", "参考"])
        wrong.active["B2"].number_format = USD
        wrong.active["C2"] = "=B2"
        error = self.api("/autofill/batch", status=400, data=params,
                         files={"template_file": ("仅美元.xlsx", acceptance.office_bytes(wrong))})
        self.assertIn("amount currency conflicts", error["detail"])

    def check_settlements(self, params, expected):
        book = Workbook()
        book.active.title = "分期"
        book.active.append([*PAYMENTS, "差额"])
        for col in "DEF":
            book.active[col + "2"].number_format = "#,##0.00;(#,##0.00)"
        book.active["G2"] = "=F2-D2-E2"
        totals = book.create_sheet("各币种汇总")
        for currency in ("CNY", "USD", "EUR"):
            totals.append([currency, f'=SUMIF(分期!C2:C2,"{currency}",分期!F2:F2)'])
        for name, template in (("结算.xlsx", acceptance.office_bytes(book)),
                               ("分期.docx", word_table([PAYMENTS, ("",) * len(PAYMENTS)]))):
            kwargs = dict(data=params, files={"template_file": (name, template)})
            preview = self.api("/autofill/preview", **kwargs)
            self.assertEqual({t["target"]: t["source"] for t in preview["targets"]},
                             dict(zip(PAYMENTS, LEDGER, strict=True)))
            output = self.api("/autofill/batch", **kwargs)
            self.assertEqual(output["fill_summary"]["written_rows"], 10)
            stream = BytesIO(self.downloaded_file(output, name).read_bytes())
            if name.endswith(".docx"):
                self.assertEqual([tuple(c.text for c in r.cells) for r in Document(stream).tables[0].rows],
                                 [PAYMENTS, *(tuple(str(row[k]) for k in LEDGER) for row in expected)])
                continue
            filled = load_workbook(stream)
            try:
                sums = {"CNY": Decimal(0), "USD": Decimal(0), "EUR": Decimal(0)}
                for i, data in enumerate(expected, 2):
                    key, period, currency, net, tax, gross, formula = [c.value for c in filled["分期"][i]]
                    self.assertEqual((key, period, currency), tuple(data[k] for k in LEDGER[:3]))
                    self.assertTrue(all(type(x) in (int, float) for x in (net, tax, gross)))
                    self.assertEqual([Decimal(str(x)) for x in (net, tax, gross)],
                                     [Decimal(str(data[k]).replace("(", "-").replace(")", "")) for k in LEDGER[3:]])
                    self.assertEqual(formula, f"=F{i}-D{i}-E{i}")
                    sums[currency] += Decimal(str(gross))
                self.assertEqual(sums, {"CNY": Decimal("113.22"), "USD": 113, "EUR": 226})
                self.assertEqual(list(filled["各币种汇总"].values),
                                 [(c, f'=SUMIF(分期!C2:C11,"{c}",分期!F2:F11)') for c in sums])
            finally:
                filled.close()

    def duplicates(self, ids, version, expected):
        url = "/results/duplicates/"
        items = [dict(task_id=t, version=version if i == 1 else 0) for i, t in enumerate(ids)]
        scope = dict(items=items, fields=["Order ID", "Item code"])
        reply = self.api(url + "groups", json=scope)
        self.assertEqual((reply["total"], reply["rows"]), (1, 3))
        group = dict(scope, snapshot=reply["snapshot"], group=0)
        detail = self.api(url + "detail", json=group)
        self.assertEqual([r["task_id"] for r in detail["rows"]], ids)
        for row, source in zip(detail["rows"], expected[::2], strict=True):
            labels = [label.casefold() for label in detail["columns"]]
            self.assertEqual(dict(zip(labels, row["values"], strict=True)),
                             {key.casefold(): str(value) for key, value in source.items()})
        return group

    def check_templates(self, params, current):
        for name, content, options in [
            ("结算.xlsx", settlement_form(), {"sheet_name": "采购明细"}),
            ("合同.docx", word_table([TARGETS, ("",) * 4]), {}),
        ]:
            kwargs = dict(data={**params, **options}, files={"template_file": (name, content)})
            preview = self.api("/autofill/preview", **kwargs)
            self.assertEqual({t["target"]: t["source"] for t in preview["targets"]},
                             dict(zip(TARGETS, COLUMNS, strict=True)))
            output = self.api("/autofill/batch", **kwargs)
            self.assertEqual(output["fill_summary"]["written_rows"], 6)
            stream = BytesIO(self.downloaded_file(output, name).read_bytes())
            if name.endswith(".docx"):
                table = Document(stream).tables[0]
                self.assertEqual([tuple(cell.text for cell in row.cells) for row in table.rows],
                                 [TARGETS, *(tuple(str(row[k]) for k in COLUMNS) for row in current)])
                continue
            book = load_workbook(stream)
            try:
                sheet = book["采购明细"]
                self.assertEqual(book["汇总"]["A1"].value, "='采购明细'!$E$8")
                self.assertEqual(sheet["E8"].value, "=SUM(E2:E7)")
                amounts = [1234.5, -12.5, 1234.5, 0, 1234.5, -45.75]
                rates = [0.125, -0.025, 0.125, 0, 0.125, 0]
                for i, (record, amount, rate) in enumerate(zip(current, amounts, rates, strict=True), 2):
                    self.assertEqual([c.value for c in sheet[i]], [
                        record["Order ID"], record["Item code"], amount, rate, f"=C{i}*(1+D{i})*'参数'!$A$1"])
                    self.assertEqual([c.number_format for c in sheet[i][2:]], [USD, RATE, USD])
                self.assertEqual(sum(Decimal(str(c.value)) for c in sheet["C"][1:7]), Decimal("3645.25"))
            finally:
                book.close()
