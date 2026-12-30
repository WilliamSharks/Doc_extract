"""Generated browser inputs and independent checks on completed downloads."""
import csv
import hashlib
import json
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook, load_workbook

from tests.test_offline_acceptance import office_bytes, source_xlsx


def duplicate_sheet(prefix, note, decoy):
    book = Workbook()
    sheet = book.active
    sheet.append(["ID", "@Amount", "Note"])
    for row in range(305):
        # Amount alone matches every row, ID alone also finds the decoy.
        identifier = "=1+2" if row == 60 else "decoy" if row == decoy else f"{prefix}{row:03}"
        sheet.append([identifier, row, note])
    sheet["A62"].data_type = "s"
    return office_bytes(book)


def finance_sheet(payments):
    """Only C-7 / 01 / CNY / +113 matches. Keep other currencies and credits distinct."""
    book = Workbook()
    sheet = book.active
    sheet.append(["Contract No", "Installment", "CCY", "Net Amount", "Tax Rate", "Tax Amount",
                  "Gross Amount", "Contract Total", "Original", "Refund", "After Refund"])
    if payments:
        sheet.append(["C-7", "01", "USD", 100, "13%", 13, 113, 113, 226, 113, 113])
        sheet.append(["C-7", "01", "RMB", 100, "13%", 13, 113, 226])
        sheet.append(["C-7", "02", "CNY", "(100)", "13%", "(13)", "(113)", 226, 226, "(113)", 113])
        sheet.append(["C-7", "04", "CNY", 100, "13%", 13, 113, 226])  # Short by 113.
    else:
        sheet.append(["C-7", "01", "CNY", 100, "13%", 13, 113, 113, 226, 113, 113])
        sheet.append(["C-7", "02", "CNY", 100, "13%", 13, 113, 113])
        # The reversal was added instead of deducted from the original 226.
        sheet.append(["C-7", "03", "CNY", "(100)", "13%", "(13)", "(113)", 113, 226, "(113)", 339])
        sheet.append(["C-7", "01", "EUR", 100, "13%", 13, 113, 113])
        sheet.append(["FX-9", "01", "USD", "€100", "13%", 13, 113, 113])
        sheet.append(["TX-1", "01", "CNY", 100, "13%", "13.01", "113.01", "113.01"])
    return office_bytes(book)


def refund_splits(data):
    if "splits" in data:
        return data["splits"]
    # The single-reference ledger predates split tracking. Both credits
    # reduce the same 80-unit receipt, which must keep its original row.
    return [[*part, "10", before, after]
            for part, (before, after) in zip(data["refunds"], [("80", "70"), ("70", "60")], strict=True)]


_REFUND_CASES = ("finance-targeted", "finance-split", "finance-exact")


def refund_drafts(case, data, messages):
    if case == "finance-exact":
        # Every invalid single-cell edit of the last refund replaces the
        # previous draft. Other edits have independent unit test coverage.
        row = data["splits"][-1][0]
        column = data["rule"]["refund_ref"]
        edits = [(row, change[column], findings[0][1]) for i, change, findings in data["edits"]
                 if i == row and list(change) == [column] and len(findings) == 1 and findings[0][0] == row]
    elif case == "finance-split":
        edits = [(6, "C-03,FX", "refund_scope"), (6, "C-03;C-03", "refund_duplicate"),
                 (6, "C-03,B-02", "refund_total"), (6, "=A-01;;C-03", "refund_list")]
    else:
        edits = [(5, "FX", "refund_scope")]
    return [[i, ref, *messages[reason]] for i, ref, reason in edits]


def inputs(case):
    if case == "pdf-tools":
        from docx import Document
        from tests.test_pdf_marks import document
        template = Document()
        template.add_paragraph("Amount: {{Amount}}")
        return {"FIXTURE": document(3)[1], "PDF_TEMPLATE": office_bytes(template)}
    if case in ("finance-editor", "finance-conflict"):
        case = "finance-exact"
    if case == "dpi":
        return {"FIXTURE": b""}
    if case == "duplicates":
        return {"FIXTURE": duplicate_sheet("A", "left-note", 20),
                "SECOND": duplicate_sheet("B", "right-note", 21)}
    if case == "finance":
        return {"FIXTURE": finance_sheet(False), "SECOND": finance_sheet(True)}
    if case in ("finance-audit", "finance-reversal", *_REFUND_CASES):
        # Keep the browser's expected version and results independent of the
        # server under test, including when a stale page is served.
        fixture = json.loads(Path(__file__).with_name("finance_cases.json").read_text(encoding="utf-8"))
        data = fixture[case.removeprefix("finance-")]
        book = Workbook()
        book.active.append(data["columns"])
        for row in data["rows"]:
            book.active.append(row)
        if case in _REFUND_CASES:
            # The source IDs start with "=". They are literal text in the workbook.
            for cells in book.active:
                for cell in cells:
                    if cell.data_type == "f":
                        cell.data_type = "s"
            golden = dict(data, engine=fixture["engine_version"], splits=refund_splits(data),
                          explicit=case == "finance-exact",
                          invalid=refund_drafts(case, data, fixture["messages"]))
            return {"FIXTURE": office_bytes(book), "TARGETED": json.dumps(golden).encode("ascii")}
        if case == "finance-reversal":
            golden = dict(data, engine=fixture["engine_version"], message=fixture["messages"]["overdue"])
            return {"FIXTURE": office_bytes(book), "REVERSAL": json.dumps(golden).encode("ascii")}
        golden = dict(engine=fixture["engine_version"], expected=data["expected"], allocations=data["allocations"],
                      message=fixture["messages"][data["expected"]["reason"]])
        return {"FIXTURE": office_bytes(book), "AUDIT_RULE": json.dumps(data["rule"]).encode("ascii"),
                "AUDIT_GOLDEN": json.dumps(golden).encode("ascii")}
    if case == "finance-pages":
        # Three paid installments and one future balance span four server pages.
        book = Workbook()
        book.active.append(["Contract No", "Installment", "CCY", "Payment", "Contract Total",
                            "Payment Status", "Due Date"])
        installments = (0, 10, 20, 300)
        for row in range(305):
            if row in installments:
                schedule = ["Upcoming", "2026-07-01"] if row == 300 else ["Paid", "2026-06-01"]
                book.active.append(["C-7", str(installments.index(row) + 1), "CNY", 100, 400, *schedule])
            else:
                book.active.append([f"K{row}", "1", "USD", 100, 100, "Paid", "2026-06-30"])
        return {"FIXTURE": office_bytes(book)}
    if case == "template":
        source = Workbook()
        source.active.title = "Ledger"
        source.active.append(["ID", "Amount", "Client"])
        source.active.append(["A001", 100, "Alice"])
        source.active.append(["A002", 200, "Bob"])
        form = Workbook()
        form.active.title = "Summary"
        form.active.append(["Title", "Total"])
        form.active["B2"] = "=SUM(Data!B2:B3)"
        form.create_sheet("Data").append(["ID", "Amount", "Buyer"])
        return {"FIXTURE": office_bytes(source), "TEMPLATE": office_bytes(form)}
    return {"FIXTURE": source_xlsx(hide_details=True)}


def check_reports(files):
    summary = dict(files=2, skipped=0, total=1, rows=2, kept=1, ignored=1, pending=0, fields=["@amount", "id"])
    records = [dict(group=1, task=1, row=61, status="keep"), dict(group=1, task=2, row=61, status="ignore")]
    if json.loads(files["json"].read_text(encoding="utf-8")) != dict(summary=summary, records=records):
        raise RuntimeError("Unexpected duplicate report data or extra private fields")
    with files["csv"].open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    # Only summary fields and one-based business coordinates may appear.
    # The leading @ in the combined field label must be escaped in CSV.
    expected = [["kind", *summary, *records[0]],
                ["summary", "2", "0", "1", "2", "1", "1", "0", "'@amount | id", "", "", "", ""]]
    expected.extend(["member", *([""] * len(summary)), *map(str, record.values())] for record in records)
    if rows != expected:
        raise RuntimeError("Unexpected duplicate CSV columns, formula protection or decisions")


def check_audits(files):
    """v1 uses its saved cutoff. The new v0 calculation includes the next day's receipt."""
    from backend import finance

    if {path.name for path in files.values()} != {"installment-audit-v1.json", "installment-audit-v0.csv"}:
        raise RuntimeError("Audit downloads did not preserve their version labels")
    case = json.loads(Path(__file__).with_name("finance_cases.json").read_text(encoding="utf-8"))["audit"]

    def digest(rule):
        return hashlib.sha256(json.dumps(rule, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    expected = {k: v for k, v in case["expected"].items() if k not in ("view", "offset", "limit", "total")}
    original = dict(case["rule"], tolerance=0)
    current = dict(original, as_of="2026-07-08", grace_days=3, holidays=["2026-07-01"], workdays=["2026-07-05"])
    tax = dict(type="tax", column="Tax", base="Base", rate="Rate", tolerance=0)
    expected.update(source="snapshot", sha256=digest(original), engine_version=finance.ENGINE_VERSION,
                    snapshot_engine_version="0.9.0")
    report = json.loads(files["json"].read_text(encoding="utf-8"))
    day = report["audit"]["snapshot_review_date"]
    snapshot = dict(rules=[original, tax], review_date=day, engine_version="0.9.0")
    expected.update(snapshot_review_date=day, snapshot_sha256=digest(snapshot))
    expected.update(gross="110", paid="90", unpaid="10", overdue="10", allocations=case["allocations"])
    expected["entries"][0].update(allocated="50", balance="10")
    expected["entries"][3].update(gross="80", net="80")
    expected["allocations"][2]["amount"] = "50"
    if report != dict(version=1, draft=False, audit=expected):
        raise RuntimeError("Intermediate audit report differs from the expected ledger")
    with files["csv"].open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    # On July 7 the credit reduced the July 2 receipt. The July 8 receipt
    # must fund the remaining 20 on the first plan and 20 on the third.
    links = [("4", "1", "30"), ("3", "1", "10"), ("3", "0", "40"), ("6", "0", "20"), ("6", "2", "20")]
    if ([row["record"] for row in rows] != ["summary"] + ["entry"] * 7 + ["allocation"] * len(links) or
            {(r["source"], r["as_of"], r["sha256"]) for r in rows} != {("current", "2026-07-08", digest(current))} or
            {r["engine_version"] for r in rows} != {finance.ENGINE_VERSION} or
            any((row["version"], row["draft"], row["currency"]) != ("0", "false", "CNY") for row in rows) or
            (rows[0]["paid"], rows[0]["unpaid"], rows[1]["deadline"]) != ("140", "0", "2026-07-07") or
            rows[6]["net"] != "'-20" or
            [(r["payment_row"], r["plan_row"], r["amount"]) for r in rows[8:]] != links):
        raise RuntimeError("Original audit CSV did not preserve credit, grace period or allocations")


def check_targeted(files, scenario):
    fixture = json.loads(Path(__file__).with_name("finance_cases.json").read_text(encoding="utf-8"))
    case = fixture[scenario.removeprefix("finance-")]
    report = json.loads(files["json"].read_text(encoding="utf-8"))
    audit = report["audit"]
    explicit = scenario == "finance-exact"
    links = [[r["payment_row"], r["plan_row"], r["amount"], r["payment_id"]] for r in audit["allocations"]]
    splits = refund_splits(case)
    parts = [[r["row"], p["payment_row"], p["payment_id"], p["amount"], p["before"], p["after"]]
             for r in audit["entries"] for p in r["refund_splits"]]
    refs = {r["row"]: (r["refund_ref"], r["refund_payment_row"]) for r in audit["entries"] if r["refund_ref"]}
    refunds = {row: (case["rows"][row][case["columns"].index(case["rule"]["refund_ref"])],
                     None if "splits" in case else payment) for row, payment, *_ in splits}
    if (report["version"] or report["draft"] or audit["targeted"] is not True
            or audit["engine_version"] != fixture["engine_version"] or audit["paid"] != case["paid"]
            or links != case["links"] or refs != refunds or parts != splits):
        raise RuntimeError("Targeted JSON has incorrect payment IDs, allocations or referenced rows")
    if audit["refund_precision"] != 2:
        raise RuntimeError("Unexpected currency precision in refund JSON")
    if any(part.get("requested") != (part["amount"] if explicit else None)
           for entry in audit["entries"] for part in entry["refund_splits"]):
        raise RuntimeError("Incorrect requested amounts in refund JSON")
    with files["csv"].open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    parts = [[int(r["row"]), int(r["refund_payment_row"]), r["refund_ref"], r["refund_amount"],
              r["balance_before"], r["balance_after"]] for r in rows if r["refund_amount"]]
    expected_parts = [[row, payment, "'" + key if key.startswith("=") else key, amount, before, after]
                      for row, payment, key, amount, before, after in splits]
    if parts != expected_parts or any(row["targeted"] != "true" for row in rows):
        raise RuntimeError("Incorrect CSV refund order, balance or escaped ID")
    if any(row["refund_precision"] != "2" or row["requested_amount"] != (row["refund_amount"] if explicit else "")
           for row in rows):
        raise RuntimeError("Incorrect requested amounts or precision in refund CSV")
    if "splits" in case:
        for row, (reference, _) in refunds.items():
            pos = next(i for i, r in enumerate(rows) if r["record"] == "entry" and r["row"] == str(row))
            original = rows[pos]
            # Each pair of debit lines belongs directly under its refund.
            escaped = "'" + reference if reference.startswith("=") else reference
            if (original["refund_ref"] != escaped or original["refund_payment_row"] or original["refund_amount"]
                    or [(r["record"], r["row"]) for r in rows[pos+1:pos+3]] != [("refund_split", str(row))] * 2):
                raise RuntimeError("Split CSV lost its original references or individual debit records")
        return
    identifiers = [(row["payment_id"], row["refund_ref"], row["refund_payment_row"]) for row in rows
                   if row["payment_id"] or row["refund_ref"]]
    expected = [("'=A-01", "", ""), ("B-02", "", ""), ("", "'=A-01", "2"), ("", "'=A-01", "2"),
                ("'=A-01", "", ""), ("B-02", "", ""), ("B-02", "", "")]
    if identifiers != expected or any(row["record"] == "refund_split" for row in rows):
        raise RuntimeError("Targeted CSV lost original rows or formula prefix protection")


def check_downloads(case, downloads):
    paths = list(downloads.iterdir())
    files = {path.suffix.lower().lstrip("."): path for path in paths}
    if case == "pdf-tools":
        from pypdf import PdfReader
        if len(paths) != 1 or "pdf" not in files:
            raise RuntimeError("Expected one PDF download")
        pages = PdfReader(files["pdf"]).pages
        if [(p.extract_text().strip(), p.rotation) for p in pages] != [("Source 3", 0), ("Source 1", 90)]:
            raise RuntimeError("The downloaded PDF does not match the edited page order and rotation")
        return
    expected = {"duplicates": {"csv", "json"}, "finance-audit": {"csv", "json"},
                **dict.fromkeys(_REFUND_CASES, {"csv", "json"}),
                "template": {"xlsx"}, "export": {"xlsx"}}.get(case, set())
    if len(paths) != len(expected) or set(files) != expected:
        raise RuntimeError(f"{case}: missing, unexpected or incomplete download")
    if case == "duplicates":
        check_reports(files)
    elif case in _REFUND_CASES:
        check_targeted(files, case)
    elif case == "finance-audit":
        check_audits(files)
    elif "xlsx" in files:
        # Cached values alone cannot distinguish safe text from an executable formula.
        with closing(load_workbook(files["xlsx"], data_only=False)) as book:
            if case == "template":
                if book.sheetnames != ["Summary", "Data"] or book["Summary"]["B2"].value != "=SUM(Data!B2:B3)":
                    raise RuntimeError("Template sheet order or cross-sheet formula changed")
                rows = [[str(cell.value) for cell in row] for row in book["Data"].rows]
                if rows != [["ID", "Amount", "Buyer"], ["A001", "100", "Alice"], ["A002", "200", "Bob"]]:
                    raise RuntimeError("The filled worksheet does not match the saved mapping")
                return
            header, *rows = book.active.rows
            if [cell.value for cell in header] != ["ID", "Amount", "Checks / Units", "Checks / Active"]:
                raise RuntimeError("Unexpected export columns")
            if [row[0].value for row in rows] != [f"R{i:03}" for i in range(305)]:
                raise RuntimeError("The download must include the entire selected worksheet in order")
            if rows[10][1].value != "=1+2" or rows[10][1].data_type != "s":
                raise RuntimeError("The saved edit must be exported as literal text")
