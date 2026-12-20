"""Exercise CDP event ordering without starting a browser."""
import unittest
from unittest.mock import Mock

from tests.browser_keys import _reload_main_frame


class BrowserReloadTests(unittest.TestCase):
    def test_each_reload_waits_for_its_own_main_document(self):
        loaded = {('page', 'blank'), ('page', 'first')}
        # A fast page may finish before the Page.reload reply.
        early = Mock(side_effect=lambda *a, **kw: loaded.add(('page', 'draft')))
        loader = _reload_main_frame(early, self.fail, loaded, 'page', 'first')
        early.assert_called_once_with('Page.reload', loaderId='first')
        self.assertEqual(loader, 'draft')

        # On the next reload neither a stale notification nor a child frame
        # should release the driver before the new main document loads.
        events = iter([('page', 'first'), ('child', 'child-2'), ('page', 'saved')])
        read = Mock(side_effect=lambda: loaded.add(next(events)))
        late = Mock()
        self.assertEqual(_reload_main_frame(late, read, loaded, 'page', loader), 'saved')
        late.assert_called_once_with('Page.reload', loaderId='draft')
        self.assertEqual(read.call_count, 3)

    def test_reload_does_not_swallow_errors_or_restart_the_timeout(self):
        for error in (TimeoutError('deadline'), RuntimeError('Runtime.exceptionThrown'),
                      RuntimeError('Runtime.consoleAPICalled')):
            with self.subTest(reason=str(error)):
                call = Mock()
                with self.assertRaises(type(error)) as caught:
                    _reload_main_frame(call, Mock(side_effect=error), set(), 'page', 'previous')
                self.assertIs(caught.exception, error)
                call.assert_called_once_with('Page.reload', loaderId='previous')
