"""Exercise paged cell comparisons and safe, all-or-nothing change downloads."""
import csv
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.isolated_runtime import TEST_ROOT, api_client, load_test_app, offline_network
from backend import database, revision_history, result_revisions


class RevisionDiffTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        app = load_test_app().app
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.enterContext(patch.dict(os.environ, {"HISTORY_FILE_DIR": str(self.root / "files"),
                                                  "A23_REVISION_HISTORY_LIMIT": "2"}))
        engine = create_engine(f"sqlite:///{self.root / 'history.db'}", connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        database.initialize_schema(engine)
        self.factory = sessionmaker(bind=engine)
        self.enterContext(patch.object(database, "SessionLocal", self.factory))
        self.client = self.enterContext(api_client(app))
        self.add("rows-id", {"mode": "rows", "columns": ["Name", "Amount", "Paid"],
                             "rows": [{"Amount": 0, "Paid": False}, None, {"Name": "原始", "Paid": True}],
                             "trace_items": [{"row_index": 2, "field": "Name", "quote": "private"}],
                             "source_document": {"html": "private"}})
        self.add("fields-id", {"fields": {"Name": "Alice", "=Fee": {"value": '旧,"\n值', "quote": "private",
                                                                     "source_file": "private/path"}}})

    def add(self, task_id, data, status="parsed"):
        with self.factory() as db:
            db.add(database.ParseTask(task_id=task_id, status=status, file_name="private.txt", file_path="",
                                      result_json=json.dumps(data)))
            db.commit()

    def edit(self, task_id, version, *edits):
        changes = [dict(row=row, field=field, value=value) for row, field, value in edits]
        payload = {"items": [{"task_id": task_id, "version": version, "changes": changes}]}
        self.client.post("/results/revisions", json=payload).raise_for_status()

    def compare(self, key="rows-id", **params):
        result = self.client.get(f"/task/{key}/diff", params=params)
        result.raise_for_status()
        self.assertIn("no-store", result.headers["cache-control"])
        self.assertNotIn("private", result.text)
        return result.json()

    def export(self, ids, fmt="json", status=200, **params):
        response = self.client.get("/results/diff/export", params={"task_ids": ids, "format": fmt, **params})
        self.assertEqual(response.status_code, status, response.text[:300])
        if status == 200:
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertIn("attachment", response.headers["content-disposition"])
        else:
            self.assertNotIn("content-disposition", response.headers)
        for text in ("rows-id", "fields-id", "private", "trace_items"):
            self.assertNotIn(text, response.text)
        return response

    def test_sparse_pages_reversed_versions_and_typed_values(self):
        self.assertEqual(self.compare(), dict(from_version=0, to_version=0, total=0, changed=0, cells=[]))
        self.edit("rows-id", 0, (2, "Name", "=June"), (0, "Paid", 0), (0, "Amount", False), (1, "Name", "Added"))
        self.edit("rows-id", 1, (2, "Name", "July"))
        page = self.compare(to_version=1, limit=2)
        self.assertEqual((page["changed"], page["total"]), (4, 4))
        self.assertEqual([item["field"] for item in page["cells"]], ["Amount", "Paid"])
        self.assertIs(page["cells"][0]["after"], False)
        self.assertIs(page["cells"][1]["before"], False)
        self.assertIs(type(page["cells"][1]["after"]), int)
        full = self.compare(changed_only=False, offset=2, limit=3)
        self.assertEqual((full["changed"], full["total"]), (4, 9))
        self.assertEqual(full["cells"][1], dict(row=1, field="Name", before=None, after="Added", changed=True))
        self.assertFalse(full["cells"][2]["changed"])
        self.assertEqual(self.compare(offset=4)["cells"], [])
        reverse = self.compare(from_version=2, to_version=1)
        self.assertEqual(reverse["cells"], [dict(row=2, field="Name", before="July", after="=June", changed=True)])

    def test_windows_preserve_cells_for_both_directions_archives_and_fields(self):
        self.edit("rows-id", 0, (0, "Amount", False), (0, "Paid", 0), (1, "Name", "Added"))
        self.edit("rows-id", 1, (2, "Name", r"C:\private\new.txt"))
        self.edit("fields-id", 0, (1, "=Fee", 0))
        for key, start, end in (("rows-id", 0, 2), ("rows-id", 2, 0), ("rows-id", 1, 2),
                                ("rows-id", 2, 2), ("fields-id", 0, 1)):
            for only in (True, False):
                with self.subTest(key=key, start=start, end=end, changed_only=only):
                    query = dict(from_version=start, to_version=end, changed_only=only)
                    full = self.compare(key, **query)
                    self.assertNotIn("has_more", full)
                    total = full["total"]
                    for offset in (0, max(total - 2, 0), total + 1):
                        page = self.compare(key, **query, window=True, offset=offset, limit=2)
                        more = offset + 2 < total
                        self.assertEqual((page["from_version"], page["to_version"]), (start, end))
                        self.assertEqual(page["cells"], full["cells"][offset:offset + 2])
                        self.assertIs(page["has_more"], more)
                        self.assertEqual(page["total"], None if only and more else total)
                        self.assertEqual(page["changed"], total if only and not more else None)

    def test_row_windows_stop_at_lookahead_and_read_only_requested_rows(self):
        from backend import result_pages
        self.add("large", {"mode": "rows", "columns": ["Name", "Paid"],
                           "rows": [{"Name": str(i), "Paid": False, "API Key": "private", "Hidden": i}
                                    for i in range(1301)],
                           "source_document": {"html": "private" * 160000}})
        self.edit("large", 0, *((i, "Paid", 0) for i in (0, 1, 2, 3, 1300)))
        visited = {False: 0, True: 0}
        stream = result_pages.iter_rows

        def tracked(db, task_id, original=False, **options):
            for row in stream(db, task_id, original=original, **options):
                visited[original] += 1
                yield row

        with patch.object(revision_history, "read_snapshot", side_effect=AssertionError("full result decoded")), \
                patch.object(result_pages, "iter_rows", tracked):
            first = self.compare("large", window=True, limit=2)
            self.assertTrue(first["has_more"])
            self.assertIsNone(first["changed"])
            self.assertEqual([cell["row"] for cell in first["cells"]], [0, 1])
            self.assertIs(first["cells"][0]["before"], False)
            self.assertIs(type(first["cells"][0]["after"]), int)
            self.assertEqual(visited, {False: 3, True: 3})
            tail = self.compare("large", window=True, changed_only=False, offset=3899, limit=200)
            self.assertEqual(tail["total"], 3903)
            self.assertFalse(tail["has_more"])
            self.assertEqual([cell["field"] for cell in tail["cells"]], ["Hidden", "Name", "Paid", "Hidden"])
            self.assertEqual(visited, {False: 5, True: 5})
            self.assertEqual(self.compare("large", window=True, offset=4, limit=1)["total"], 5)

    def test_window_compares_secret_values_before_redacting_the_page(self):
        label = "Bearer private-token"
        self.add("masked", {"mode": "rows", "rows": [
            {label: "__A23_LLM_CONFIG__:private", "token": "private"},
            {label: {"value": False, "source_file": "private/path"}},
        ]})
        self.edit("masked", 0, (0, label, "__A23_LLM_CONFIG__:changed"), (1, label, 0))
        full = self.compare("masked")
        self.assertEqual(full["changed"], 2)
        self.assertEqual(full["cells"][0]["before"], full["cells"][0]["after"])
        for only in (False, True):
            page = self.compare("masked", window=True, changed_only=only)
            self.assertEqual(page["cells"], full["cells"])
            self.assertTrue(page["cells"][0]["changed"])
            self.assertIs(page["cells"][1]["before"], False)

    def test_late_page_uses_the_requested_snapshot_after_concurrent_save(self):
        from backend import result_pages
        self.edit("rows-id", 0, (2, "Name", "First"))
        read = result_pages.read_page
        saved = False

        def concurrent_save(*args, **kwargs):
            nonlocal saved
            page = read(*args, **kwargs)
            if not saved:
                saved = True
                with self.factory() as writer:
                    result_revisions.apply(writer, {"items": [{"task_id": "rows-id", "version": 1,
                        "changes": [dict(row=2, field="Name", value="Second")]}]})
            return page

        with patch.object(result_pages, "read_page", concurrent_save):
            page = self.compare(window=True, changed_only=False, offset=6, limit=1)
        self.assertEqual(page["to_version"], 1)
        self.assertEqual(page["cells"][0]["after"], "First")
        self.assertEqual(self.compare(window=True)["cells"][0]["after"], "Second")

    def test_downloads_use_positions_and_values_without_source_data(self):
        self.edit("fields-id", 0, (1, "=Fee", "\t+SUM(A1)"))
        self.edit("rows-id", 0, (0, "Paid", True), (2, "Name", "=June"))
        self.add("untouched", {"fields": {"Name": "private"}})
        ids = "fields-id,untouched,rows-id"
        result = self.export(ids)
        self.assertEqual(result.json(), {"changes": [
            dict(task=1, row=1, field="=Fee", before='旧,"\n值', after="\t+SUM(A1)"),
            dict(task=3, row=0, field="Paid", before=False, after=True),
            dict(task=3, row=2, field="Name", before="原始", after="=June"),
        ]})
        data = self.export(ids, "csv")
        self.assertTrue(data.content.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(list(csv.reader(StringIO(data.content.decode("utf-8-sig"), newline=""))), [
            ["task", "row", "field", "before", "after"],
            ["1", "1", "'=Fee", '旧,"\n值', "'\t+SUM(A1)"],
            ["3", "0", "Paid", "False", "True"], ["3", "2", "Name", "原始", "'=June"],
        ])
        self.assertEqual(self.compare("fields-id")["cells"][0]["row"], 1)
        self.assertFalse(any(path.is_file() for path in (self.root / "files").rglob("*")))

    def test_refuses_invalid_requests_and_unavailable_snapshots_without_partial_files(self):
        for params in ({"offset": -1}, {"limit": 0}, {"limit": 201}, {"from_version": -1}, {"to_version": 2**63}):
            self.assertEqual(self.client.get("/task/rows-id/diff", params=params).status_code, 422)
        self.export("rows-id", status=404)
        for ids in ("", "rows-id,rows-id", "rows-id,,fields-id", "invalid/id"):
            self.export(ids, status=400)
        self.export("rows-id", "xml", 400)
        self.export("rows-id,fields-id", status=400, to_version=1)
        self.add("invalid", {"fields": {"Name": "private"}}, status="error")
        self.add("preview", {"mode": "rows", "preview_rows": [{"Name": "private"}]})
        for v in range(4):
            self.edit("rows-id", v, (2, "Name", str(v)))
        self.assertEqual(self.compare()["cells"][0]["before"], "原始")
        self.assertEqual(self.compare(from_version=2)["cells"][0]["before"], "1")
        for version in (1, 5):
            self.assertEqual(self.client.get("/task/rows-id/diff", params={"from_version": version}).status_code, 409)
            self.assertEqual(self.client.get("/task/rows-id/diff",
                                             params={"window": True, "from_version": version}).status_code, 409)
            self.export("rows-id", status=409, from_version=version)
        self.export("rows-id,missing", "csv", 404)
        self.export("rows-id,invalid", status=409)
        self.export("rows-id,preview", status=409)
        with self.factory() as db:
            db.get(database.ResultRevisionHistory, ("rows-id", 2)).snapshot = b"private"
            db.commit()
        failed = self.export("rows-id", status=409, from_version=2)
        self.assertEqual(failed.json()["detail"], "The saved version is damaged and cannot be used.")
        self.assertEqual(self.compare()["changed"], 1)

    def test_old_save_cannot_pair_rows_with_a_replacement_field_layout(self):
        self.client.post("/save", json={"task_id": "rows-id", "mode": "fields",
                                       "fields": {"Name": "private"}}).raise_for_status()
        response = self.client.get("/task/rows-id/diff")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "These result layouts cannot be compared.")
        self.export("rows-id", status=409)

    def test_private_fields_do_not_shift_vertical_rows_or_leak_through_wrappers(self):
        self.add("wrapped", {"mode": "fields", "fields": {
            "API Key": "private-token", "source_file": "/private", "trace_items": "private",
            "Due": {"value": False, "quote": "private", "source_file": "private/path"}}})
        self.edit("wrapped", 0, (0, "API Key", "private-new"), (3, "Due", 0))
        full = self.compare("wrapped", changed_only=False)
        self.assertEqual((full["total"], full["changed"]), (1, 1))
        item, = full["cells"]
        self.assertEqual((item["row"], item["field"]), (3, "Due"))
        self.assertIs(item["before"], False)
        self.assertIs(type(item["after"]), int)
        self.assertEqual(self.export("wrapped").json()["changes"],
                         [dict(task=1, row=3, field="Due", before=False, after=0)])

    def test_named_credentials_are_excluded_even_when_the_value_has_no_identifiable_pattern(self):
        names = ["OPENAI_API_KEY", "Client.Secret", "云端密钥", "口令", "Local Password", "本地路径"]
        self.add("credentials", {"fields": {**dict.fromkeys(names, "private"), "Price": 22}})
        self.edit("credentials", 0, *((i, name, "hidden") for i, name in enumerate(names)),
                  (len(names), "Price", 23))
        self.assertEqual(self.compare("credentials", changed_only=False)["total"], 1)
        self.assertEqual(self.export("credentials").json()["changes"],
                         [dict(task=1, row=len(names), field="Price", before=22, after=23)])
        self.assertNotIn("hidden", self.export("credentials", "csv").text)

    def test_large_download_spool_is_removed_on_success_and_late_failure(self):
        text = "修改" * 4000
        self.add("large", {"mode": "rows", "rows": [{"Text": ""} for _ in range(50)]})
        self.edit("large", 0, *((i, "Text", text) for i in range(50)))
        csv_file = self.export("large", "csv")
        self.assertGreater(len(csv_file.content), 2**20)
        self.assertEqual(csv_file.text.count(text), 50)
        self.export("large,missing", status=404)
        self.assertFalse(any(path.is_file() for path in (self.root / "files").rglob("*")))

    def test_paths_and_credentials_are_masked_after_comparison_without_hiding_ordinary_values(self):
        label = r"C:\private\source.txt"
        sensitive = [
            r"Stored in C:\Users\private name\report.csv", "D:/private/report.txt",
            r"\\server\share\private case\invoice.pdf", "file:///Users/private/photo.jpg",
            "/home/private/report.csv", "/tmp/private.txt", "/Users/private/files",
            "OPENAI_API_KEY=private-value", "X-Api-Key: private-value", "Bearer private-token",
            "sk-private-fixture", "https://example.org/home?api_key=private",
        ]
        ordinary = ["2026/12/31", "12.50/kg", "￥20/件", "https://example.org/home/x",
                    "http://localhost:8080/tmp/files?a=1"]
        self.add("guard", {"mode": "rows", "rows": [
            {label: text} for text in sensitive + ordinary
        ]})
        changes = [text.replace("private", "hidden") for text in sensitive] + ["ok"] * len(ordinary)
        self.edit("guard", 0, *((i, label, text) for i, text in enumerate(changes)))
        page = self.compare("guard")
        self.assertEqual(page["changed"], len(changes))
        for cell in page["cells"][:len(sensitive)]:
            self.assertTrue(cell["changed"])
            self.assertEqual([cell[k] for k in ("field", "before", "after")], ["[Redacted]"] * 3)
        self.assertEqual([cell["before"] for cell in page["cells"][len(sensitive):]], ordinary)
        for fmt in ("json", "csv"):
            download = self.export("guard", fmt)
            self.assertNotIn("hidden", download.text)
            self.assertEqual(download.text.count("[Redacted]"), 3 * len(sensitive) + len(ordinary))
            for text in ordinary:
                self.assertIn(text, download.text)

    def test_concurrent_revision_cannot_mix_versions_inside_a_batch(self):
        self.edit("rows-id", 0, (2, "Name", "West"))
        read = revision_history.read_snapshot
        committed = False

        def write_between_reads(db, key, version=None):
            nonlocal committed
            result = read(db, key, version)
            if not committed:
                committed = True
                with self.factory() as writer:
                    result_revisions.apply(writer, {"items": [{"task_id": "fields-id", "version": 0,
                        "changes": [dict(row=0, field="Name", value="Bob")]}]})
            return result

        with patch.object(revision_history, "read_snapshot", write_between_reads):
            first = self.export("rows-id,fields-id").json()["changes"]
        self.assertEqual([item["task"] for item in first], [1])
        second = self.export("rows-id,fields-id").json()["changes"]
        self.assertEqual([item["task"] for item in second], [1, 2])
