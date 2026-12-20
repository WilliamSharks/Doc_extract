"""Per-source reading options and bounded diagnostics, separate from extracted cells."""
from contextlib import contextmanager
from contextvars import ContextVar

_reading = ContextVar('document_reading', default=None)


@contextmanager
def capture(sheet=''):
    """One reader can run several model/trace passes. Keep the first copy of each notice."""
    notices = []
    token = _reading.set((sheet, notices))
    try:
        yield notices
    finally:
        _reading.reset(token)


def source_sheet():
    state = _reading.get()
    return state[0] if state else ''


def notice(code, **details):
    state = _reading.get()
    if state is None:
        return
    notices = state[1]
    item = dict(code=code, **details)
    if item not in notices:
        if len(notices) < 32:
            notices.append(item)
        elif len(notices) == 32:
            notices.append({'code': 'layout_limit'})


def with_notices(result):
    """Only attach reader metadata during parsing, never take it from a model response."""
    state = _reading.get()
    if state is None or not isinstance(result, dict):
        return result
    if state[1]:
        return dict(result, reading_notices=state[1])
    if 'reading_notices' in result:
        result = result.copy()
        del result['reading_notices']
    return result
