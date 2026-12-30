"""Check the cloud-only HTML view independently of the original text and trace."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, offline_network
from backend import llm_controller, parser
from backend.embedded import excel_backend
from backend.html_text_flow import paragraph_view


PAGE = ('<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8"></head>\n'
        '<body><main>\n<p>甲地 A &amp; B：001.20 万元。</p>\n<p>乙地：0 元。</p>\n'
        '</main></body></html>\n')
PLAIN = "甲地 A & B：001.20 万元。\n\n乙地：0 元。\n"


class HtmlTextFlowTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))

    def test_order_duplicates_spaces_and_complete_references(self):
        self.assertEqual(paragraph_view(PAGE), PLAIN)
        self.assertEqual(paragraph_view("<HTML><BODY><P>009</P><P>009</P></BODY></HTML>"), "009\n\n009")
        self.assertEqual(paragraph_view("<main><p>&#x7532;&#20057;  03&nbsp;米</p></main>"), "甲乙  03\xa0米")
        self.assertEqual(paragraph_view("<p>&amp;lt; &lt; 3</p><p>四  五</p>"), "&lt; < 3\n\n四  五")

    def test_extra_markup_or_invalid_grammar_preserves_the_entire_input(self):
        for content in (
            "<p id='x'>说明</p>", "<p class='hidden'>说明</p>", "<p hidden>说明</p>",
            "<p style='display:none'>说明</p>", "<p><b>内容</b></p>", "<p>前<br>后</p>",
            "<pre>  缩进  </pre>", "<script>alert(1)</script>", "<style>p{color:red}</style>",
            "<table><tr><td>3</td></tr></table>", "<form></form>", "<!-- private -->",
            "<p>缺少结束", "<p>嵌套<p>段</p></p>", "<p> </p>", "<p>3 < 4</p>", "文字",
            "<p>&unknown;</p>", "<p>&amp</p>", "<p>&#0;</p>", "<p>&#x110000;</p>",
            "<p>&#xD800;</p>", "<p>&NewLine;</p>", "<p>A\0B</p>", "<p>&notit;</p>",
        ):
            source = PAGE.replace("</main>", content + "</main>")
            with self.subTest(content=content):
                self.assertEqual(paragraph_view(source), source)
        for source in (
            PAGE.replace("</head>", "<title>年度</title></head>"),
            PAGE.replace("</head>", '<meta name="date" content="2025"></head>'),
            PAGE.replace("utf-8", "gbk"), PAGE.replace("<body>", "<body dir='rtl'>"),
            PAGE.replace('lang="zh-CN"', 'data-source="X"'),
            PAGE.replace("</html>", ""), PAGE.replace("</body>", "</body></body>"),
            PAGE.replace("</main>", ""), PAGE + "尾部文字",
        ):
            with self.subTest(source=source):
                self.assertEqual(paragraph_view(source), source)

    def test_cloud_path_only_and_trace_still_contains_original_source(self):
        for suffix, provider, source, expected in (
            (".html", "cloud", PAGE, PLAIN), (".HTM", "cloud", PAGE, PLAIN),
            (".html", "local", PAGE, PAGE), (".txt", "cloud", PAGE, PAGE),
            (".md", "cloud", PAGE, PAGE), (".html", "cloud", PAGE + "<aside>注</aside>", PAGE + "<aside>注</aside>"),
        ):
            with self.subTest(extension=suffix, provider=provider):
                path = self.root / ("report" + suffix)
                path.write_text(source, encoding="utf-8")
                with patch.object(llm_controller, "model_kwargs_from_engine", return_value={"provider_type": provider}), \
                        patch.object(llm_controller, "_extract_one_chunk", return_value="[]") as model:
                    self.assertEqual(excel_backend.excel_analyze_document(str(path), "offline", "提取金额"), "[]")
                model.assert_called_once()
                self.assertEqual(model.call_args.args[0], expected)
                self.assertEqual(parser.extract_all_text(str(path)), source)
                trace = excel_backend.excel_build_source_trace_document(str(path), path.name)
                self.assertIn("&lt;p&gt;", trace["html"])
                self.assertEqual([r["text"] for r in trace["cell_index"]["__blocks__"]], source.splitlines())
