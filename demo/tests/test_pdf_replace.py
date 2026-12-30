"""Offline replacement tests using the toolbox HTTP route and real PDF objects."""
from io import BytesIO
import json
import unittest
from urllib.parse import unquote

from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from pypdf.generic import NameObject, NumberObject, TextStringObject

from tests.isolated_runtime import api_client, load_test_app, offline_network
from tests.test_pdf_page_references import _links, _read, _source
from tests.test_pdf_pages import _document, _labels
from backend.pdf_pages import process, replacement_proof
from backend.pdf_tools import _preview


class TestReplacePages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = [(f"{name}.pdf", _document(name, size))
                     for name, size in (("A", 6), ("B", 3), ("C", 2))]
        cls.forms = [_source("A"), _source("B")]

    def setUp(self):
        self.enterContext(offline_network())

    def test_http_proof_and_download_show_the_same_replacements(self):
        client = self.enterContext(api_client(load_test_app().app, base_url="http://127.0.0.1:8000",
                                              client=("127.0.0.1", 12345)))
        options = dict(replacePages="2，4-5", insertPlan=[dict(after=0, pages="3,1"), dict(after=0, pages="2")])
        uploads = [("files", f) for f in self.files] + [("options", (None, json.dumps(options)))]
        preview = client.post("/pdf-tools/replace-proof", files=uploads)
        self.assertEqual(preview.status_code, 200, preview.content[:150])
        self.assertIn("no-store", preview.headers["cache-control"])
        proof = preview.json()
        self.assertEqual(proof["removed"], [2, 4, 5])
        self.assertEqual(proof["total"], 6)
        self.assertEqual(proof["offset"], 1)
        self.assertEqual(proof["order"], [{"file": f, "page": p} for f, p in
                                          [(0, 1), (1, 3), (1, 1), (0, 3), (2, 2), (0, 6)]])
        output = client.post("/pdf-tools/insert", files=uploads)
        self.assertEqual(output.status_code, 200, output.content[:150])
        self.assertIn("替换页面.pdf", unquote(output.headers["content-disposition"]))
        self.assertEqual(_labels(output.content), ["A1", "B3", "B1", "A3", "C2", "A6"])
        self.assertEqual(json.loads(unquote(output.headers["X-PDF-Notes"])), proof["notes"])
        self.assertEqual(proof["thumbnails"], _preview(output.content, {"detail": True, "offset": 1})["thumbnails"])

    def test_continuous_segment_preserves_file_order_and_supports_review_of_other_pages(self):
        options = dict(replacePages="2,3", insertPlan=[dict(after=6, pages="2"), dict(after=0)])
        (_, data), = process("insert", self.files, options)
        self.assertEqual(_labels(data), ["A1", "B2", "C1", "C2", "A4", "A5", "A6"])
        for offset in (0, 6):
            proof = replacement_proof(self.files, dict(options, offset=offset), _preview)
            self.assertEqual(proof["offset"], offset)
            self.assertEqual(proof["thumbnails"], _preview(data, {"detail": True, "offset": offset})["thumbnails"])

    def test_removed_targets_do_not_bind_to_same_named_destinations(self):
        options = dict(replacePages="2", insertPages="1-2")
        book, = _read("insert", self.forms, **options)
        self.assertEqual(book.page_labels, ["A-3", "B-3", "B-4", "A-5"])
        self.assertEqual(_links(book, 0), [])
        self.assertEqual([target for target, _ in _links(book, 1)], [2] * 4)
        self.assertEqual(set(book.get_form_text_fields().values()), {"B234"})
        self.assertEqual({item.title: book.get_destination_page_number(item) for item in book.outline},
                         {"A1": 0, "A3": 3, "B1": 1, "B2": 2})
        notes = " ".join(replacement_proof(self.forms, options, _preview)["notes"])
        for expected in ("第 2 页", "内链", "表单控件", "书签", "标签", "替换文件 1"):
            self.assertIn(expected, notes)
        self.assertNotIn("234", notes)

    def test_links_across_gap_survive_with_separate_same_named_fields_and_bookmarks(self):
        base = PdfWriter(clone_from=PdfReader(BytesIO(self.forms[0][1])))
        base.add_annotation(0, Link(rect=(15, 30, 90, 50), target_page_index=2))
        stream = BytesIO()
        base.write(stream)
        book, = _read("insert", [("A.pdf", stream.getvalue()), self.forms[1]], replacePages="2")
        self.assertEqual([target for target, _ in _links(book, 0)], [4])
        book, = _read("insert", self.forms, replacePages="3", insertPages="2,1")
        self.assertEqual(set(book.get_form_text_fields().values()), {"A234", "B234"})
        self.assertEqual([target for target, _ in _links(book, 0)], [1] * 4)
        self.assertEqual([target for target, _ in _links(book, 3)], [2] * 4)
        self.assertEqual(len(book.named_destinations), 2)

    def test_replacing_every_page_skips_all_objects_from_the_original(self):
        book, = _read("insert", self.forms, replacePages="1-3", insertPages="2")
        self.assertEqual(book.page_labels, ["B-4"])
        self.assertEqual(book.get_form_text_fields(), {"amount": "B234"})
        self.assertEqual([entry.title for entry in book.outline], ["B2"])
        self.assertEqual(list(book.named_destinations), ["detail"])

    def test_same_named_bookmark_actions_and_numeric_targets_never_switch_sources(self):
        docs = []
        for filename, content in self.forms:
            source = PdfWriter(clone_from=PdfReader(BytesIO(content)))
            named = source.add_outline_item("Named", 1)
            named.get_object()["/A"][NameObject("/D")] = TextStringObject("detail")
            numeric = source.add_outline_item("Numeric", 1)
            numeric.get_object()["/A"]["/D"][0] = NumberObject(1)
            out = BytesIO()
            source.write(out)
            docs.append((filename, out.getvalue()))
        book, = _read("insert", docs, replacePages="1", insertPages="2,1")
        for title in ("Numeric", "Named"):
            self.assertEqual([book.get_destination_page_number(d) for d in book.outline if d.title == title], [2, 0])

    def test_later_main_labels_have_priority_over_incoming_duplicates(self):
        docs = [self.forms[0], self.forms[0]]
        book, = _read("insert", docs, replacePages="1", insertPages="2")
        self.assertEqual(book.page_labels, ["A-4 (2)", "A-4", "A-5"])
        self.assertEqual([book.get_destination_page_number(item) for item in book.outline if item.title == "A2"],
                         [1, 0])
        book, = _read("insert", docs, replacePages="1", insertPages="2", labelMode="renumber")
        self.assertEqual(book.page_labels, ["1", "2", "3"])

    def test_invalid_targets_never_fall_back_to_plain_insertion(self):
        for target in ("", " ", 1, None, "0", "7", "5-2", "2,1", "2,2", "1-3,3", "1,,4", "1,3,5"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                process("insert", self.files, dict(replacePages=target))
        for options in ({}, {"replacePages": "2", "offset": -1}, {"replacePages": "2", "offset": 10},
                        {"replacePages": "2", "insertPages": "3"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                replacement_proof(self.files, options, _preview)
        with self.assertRaises(ValueError):
            replacement_proof(self.files[:1], {"replacePages": "1"}, _preview)
