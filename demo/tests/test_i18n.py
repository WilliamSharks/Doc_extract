"""Check bilingual UI labels and public messages without starting the application."""
import ast
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import runpy
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / 'demo.html').read_text(encoding='utf-8')
CHINESE = re.compile(r'[\u3400-\u9fff]')


def api_messages(tree):
    """Yield static error details and response messages. Node exercises the dynamic cases."""
    literals = {node.targets[0].id: node.value for node in tree.body if isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Constant)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            details = [v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)
                       and k.value in ('message', 'detail', 'error', 'preview_note')]
        elif isinstance(node, ast.Call):
            name = getattr(node.func, 'id', '') or getattr(node.func, 'attr', '')
            if name.endswith('HTTPException'):
                details = node.args[1:2] + [arg.value for arg in node.keywords if arg.arg == 'detail']
            elif name in {'LearningError', 'DocumentReadError', 'InvalidModelConfig', 'InvalidModelURL',
                          'ModelRequestError', 'TimeoutError'}:
                details = node.args[:1]
            else:
                continue
        else:
            continue
        for value in details:
            if isinstance(value, ast.Name):
                value = literals.get(value.id)
            if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value:
                yield value.lineno, value.value


class StaticControls(HTMLParser):
    def __init__(self):
        super().__init__()
        self.missing = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        props = dict(attrs)
        for name in ('placeholder', 'data-placeholder', 'aria-label', 'title', 'label'):
            if props.get(name) and not props.get('data-zh-' + name):
                self.missing.append((tag, name, props[name]))
        if tag not in {'br', 'hr', 'img', 'meta', 'input', 'link', 'source', 'col', 'wbr'}:
            self.stack.append((tag, bool(props.get('data-zh'))))

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()

    def handle_data(self, data):
        if not self.stack:
            return
        tag, labelled = self.stack[-1]
        if tag in {'script', 'style'} or labelled:
            return
        text = data.strip()
        if text in {'English', '中文', 'DeepSeek', 'Kimi', 'Times New Roman', 'Arial', 'Excel', 'Word'}:
            return
        if re.search('[a-zA-Z]{2}', text) or CHINESE.search(text):
            self.missing.append((tag, 'text', text))


class BilingualInterfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        start = PAGE.index('{', PAGE.index('const translations ='))
        cls.pairs, _ = json.JSONDecoder(object_pairs_hook=list).raw_decode(PAGE, start)

    def test_static_controls_have_chinese_labels_and_accessible_names(self):
        parser = StaticControls()
        parser.feed(PAGE[PAGE.index('<body'):PAGE.index('<script id="ui-language">')])
        self.assertEqual(parser.missing, [])

    def test_translation_table_can_be_reversed_without_losing_entries(self):
        zh, en = zip(*self.pairs)
        self.assertEqual(len(zh), len(set(zh)))
        self.assertEqual(len(en), len(set(en)))
        for original, translation in self.pairs:
            self.assertTrue(original.strip() and translation.strip())
            self.assertRegex(original, CHINESE)
            self.assertNotRegex(translation, CHINESE)

    def test_backend_messages_have_chinese_translations(self):
        english = {en for _, en in self.pairs}
        # The standalone toolbox serves Chinese API details and translates in its own page.
        tools = (ROOT / 'pdf-tools.html').read_text(encoding='utf-8')
        table, _ = json.JSONDecoder(object_pairs_hook=list).raw_decode(
            tools, tools.index('{', tools.index('const pdfToolMessages =')))
        self.assertEqual(len(table), len(dict(table)))
        for original, translation in table:
            self.assertRegex(original, CHINESE)
            self.assertTrue(translation.strip())
            self.assertNotRegex(translation, CHINESE)
        toolbox = dict(table)
        missing = []
        for path in sorted((ROOT / 'backend').rglob('*.py')):
            for line, message in api_messages(ast.parse(path.read_bytes())):
                translations = toolbox if path == ROOT / 'backend' / 'pdf_tools.py' else english
                if message not in translations:
                    missing.append((path.name, line, message))
        self.assertEqual(missing, [])

    def test_reference_pdf_dependency_error_keeps_the_cause_private(self):
        # Importing the learning router would create product data directories.
        service = runpy.run_path(str(ROOT / 'backend' / 'learning' / 'service.py'))
        with patch.dict(sys.modules, {'pdfplumber': None}), self.assertRaises(service['LearningError']) as caught:
            service['extract_source_text'](Path('sample.pdf'))
        self.assertEqual(str(caught.exception), 'Reading a reference PDF requires pdfplumber.')
        self.assertIsInstance(caught.exception.__cause__, ImportError)
