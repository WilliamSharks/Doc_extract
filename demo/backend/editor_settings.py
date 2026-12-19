"""Public draft limits. Only validated decimal numbers belong in the served HTML."""
import os
import re


_DEFAULTS = (30, 4096)
_MARKER = b'<meta name="a23-draft-policy" data-days="%d" data-kib="%d">'
DEFAULT_MARKER = _MARKER % _DEFAULTS


def _integer(name, lower, upper, default):
    raw = os.getenv(name, '')
    if re.fullmatch(r'[1-9][0-9]{0,3}', raw):
        number = int(raw)
        if lower <= number <= upper:
            return number
    return default


def policy_marker():
    days = _integer('A23_DRAFT_RETENTION_DAYS', 1, 365, _DEFAULTS[0])
    kib = _integer('A23_DRAFT_CAPACITY_KIB', 256, 4096, _DEFAULTS[1])
    return _MARKER % (days, kib)
