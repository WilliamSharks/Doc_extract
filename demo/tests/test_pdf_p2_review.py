"""Only fixed categories and counts should leave the local review index."""
import unittest

from openpyxl import Workbook

from backend import pdf_office as office
from backend.pdf_tool_common import current_job, review, warn
from backend.pdf_tools import _Job
from tests.test_pdf_mark_risks import document, run_job


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.job = _Job()
        self.addCleanup(current_job.reset, current_job.set(self.job))

    def test_long_outputs_do_not_depend_on_free_text_notes(self):
        for page in range(1, 1001):
            warn(f"page {page}")
            review("footer", page)
        review("printed amount", 10)
        review("amount", -1)
        review("amount", 1001)
        review("amount", 1, -2)
        review("image", 42, 2)
        review("image", 42, 3)
        self.assertEqual(len(self.job.notes), 200)
        self.assertEqual(self.job.review, {"footer": [0]+[1]*1000, "image": [0]*42+[5]})
        self.assertEqual(_Job().review, {})

    def test_review_only_counts_unresolved_amounts_on_the_source_page(self):
        book = Workbook()
        book.remove(book.active)
        grid = office._Table([["ID", "Amount"], ["1", "USD 15"], ["2", "RMB 100"]],
                             [0, 1, 2], [0, 1, 2, 3])
        office._excel_blocks(book, 4, [grid], {"inferTypes": True})
        self.assertEqual(self.job.review, {"amount": [0]*5+[2]})

    def test_mark_review_uses_original_page_numbers_after_selection(self):
        src = document(4, lambda c, _: c.drawString(190, 300, "$440"))
        job, _ = run_job("watermark", src, dict(pages="2,4", text="TEST", angle=0))
        self.assertEqual(job.review, {"mark": [0, 0, 1, 0, 1]})
        self.assertEqual(self.job.review, {})
