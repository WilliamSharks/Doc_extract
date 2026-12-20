"""Source selection, value formats and bounded diagnostics for read-only Excel worksheets."""
from datetime import datetime, time
from decimal import Decimal
from functools import lru_cache
import re
from typing import NamedTuple
from xml.etree.ElementTree import iterparse

from openpyxl.reader.excel import ExcelReader
from openpyxl.styles.numbers import BUILTIN_FORMATS
from openpyxl.utils import range_boundaries
from openpyxl.xml.constants import SHEET_MAIN_NS

from backend.layout import notice, source_sheet


NO_CACHED_ROWS = ('No readable data rows found in the Excel workbook. Some formulas have no cached values. '
                  'Recalculate and save the workbook in Excel, then upload it again.')
_FORMULA, _VALUE, _CELL, _MERGE = (f'{{{SHEET_MAIN_NS}}}{tag}' for tag in ('f', 'v', 'c', 'mergeCell'))

# Recognize complete masks only. In particular, never interpret a condition
# such as [<100] as a colour, or a quoted percent as a multiplier.
_CURRENCY = r'[¥￥$€£]|EUR|USD|CNY|RMB'
_SYMBOL = rf'(?:"(?:{_CURRENCY})"|[¥￥$€£])'
_PARENS = re.compile(rf'({_SYMBOL})? *\(([^()]+)\) *({_SYMBOL})?')
_COLOR = re.compile(r'^\[(?:black|blue|cyan|green|magenta|red|white|yellow|color[0-9]{1,2})\]', re.I)
_DECORATION = re.compile(
    r'"[^"]*"|[_*][ ()-]|\\[()¥￥$€£ -]|\[\$(?P<currency>[¥￥$€£]|(?:EUR|USD|CNY|RMB) ?)(?:-[0-9A-Fa-f]{1,8})?\]'
)
_NUMBER = re.compile(
    r'(?P<prefix>(?:"[\w .¥￥$€£-]{1,24}"|[¥￥$€£]) *)?'
    r'(?P<integer>0{1,32}|#,##0)'
    r'(?:\.(?P<decimal>0{1,16}#{0,16}|#{1,16}))?'
    r'(?P<percent>%)?(?P<suffix> *(?:"[\w .¥￥$€£%-]{1,24}"|[¥￥$€£]))?'
)


class _NumberStyle(NamedTuple):
    integer: str
    decimals: int
    prefix: str
    suffix: str
    percent: bool
    currency: str
    parentheses: bool


def _clean_token(match):
    token = match[0]
    if token.startswith('"'):
        return token
    if token.startswith('\\'):
        return token[1:]
    if match['currency']:
        return '"' + match['currency'] + '"'
    return ''  # Accounting alignment and repeated padding have no cell value.


def _section(text, negative):
    brackets = False
    if negative:
        # Built-in accounting places the currency outside the parentheses.
        # Normalize both forms to one signed business value, e.g. ($12.50).
        if match := _PARENS.fullmatch(text):
            brackets = True
            text = (match[1] or '') + match[2].strip() + (match[3] or '')
        else:
            text = re.sub(rf'^({_SYMBOL})? *- *', r'\1', text)
    match = _NUMBER.fullmatch(text)
    if not match:
        return None
    prefix = (match['prefix'] or '').replace('"', '')
    suffix = (match['suffix'] or '').replace('"', '')
    currency = (prefix + suffix).strip().replace('￥', '¥')
    if not re.fullmatch(_CURRENCY, currency):
        if len(re.findall(r'[¥$€£]', currency)) > 1:
            return None
        currency = ''
    if currency and match['percent']:
        return None
    return _NumberStyle(match['integer'], (match['decimal'] or '').count('0'), prefix, suffix,
                        bool(match['percent']), currency, brackets)


@lru_cache(maxsize=256)
def _styles(mask):
    # Some openpyxl versions expose built-in accounting format 44 without
    # its three separators. Only repair that exact library constant.
    if mask == BUILTIN_FORMATS.get(44) and ';' not in mask:
        mask = mask.replace(')_(', ');_(')
    parts = mask.split(';')
    if len(parts) > 4:
        return None
    parts = [_DECORATION.sub(_clean_token, _COLOR.sub('', part.strip())).strip() for part in parts]
    if len(parts) == 4 and parts[3] not in ('', '@'):
        return None
    positive = _section(parts[0], False)
    if not positive:
        return None
    negative = _section(parts[1], True) if len(parts) > 1 else positive
    zero = positive
    if len(parts) > 2:
        # A dash is the accounting display of a real zero, not an empty cell.
        # Retain its unit and precision instead of emitting a missing value.
        literal = parts[2].replace('"', '').replace('￥', '¥').strip()
        if literal.rstrip('?').strip() not in ('', '-', positive.currency + '-'):
            zero = _section(parts[2], False)
    if not negative or not zero:
        return None
    if (negative.currency, negative.percent) != (positive.currency, positive.percent):
        return None
    if (zero.currency or zero.percent) and (zero.currency, zero.percent) != (positive.currency, positive.percent):
        return None
    return positive, negative, zero


def number_styles(mask):
    """Positive, negative and zero formats with one consistent unit, or None."""
    return _styles(mask) if mask and len(mask) <= 255 else None


def percent_format(mask):
    """Only a real percent token scales a number, not a quoted percent sign."""
    return bool((styles := number_styles(mask)) and styles[0].percent)


def source_value(cell):
    """Preserve typed values unless a supported display convention adds meaning.

    openpyxl already handles workbook epochs, typed dates and cached formulas.
    Numeric masks add minimum precision only. Never round away stored digits.
    """
    value = cell.value
    if isinstance(value, datetime):
        # Avoid a spurious midnight on date-only fields. Retain any real time
        # and an explicitly requested time, even if it happens to be midnight.
        mask = cell.number_format or ''
        if value.time() != time.min or len(mask) > 128:
            return value
        mask = re.sub(r'"[^"]*"|\\.|\[\$[^]]*\]', '', mask).lower()
        if ('y' in mask or 'd' in mask) and not re.search(r'[hs:;]|\[m+\]', mask):
            return value.date().isoformat()
        return value
    if type(value) not in (int, float) or not cell.has_style:
        return value
    styles = number_styles(cell.number_format)
    if not styles:
        return value
    number = Decimal(str(value))
    if not number.is_finite():
        return value
    style = styles[1] if value < 0 else styles[0] if value else styles[2]
    if style.percent:
        # Shift the decimal point exactly, independent of binary float errors
        # and the caller's active decimal context.
        sign, digits, exponent = number.as_tuple()
        number = Decimal((sign, digits, exponent + 2))
    grouped = style.integer == '#,##0'
    whole, _, tail = format(number.copy_abs(), ',f' if grouped else 'f').partition('.')
    if not grouped:
        whole = whole.zfill(len(style.integer))
    tail = tail.rstrip('0').ljust(style.decimals, '0')
    shown = style.prefix + whole + ('.' + tail if tail else '') + ('%' if style.percent else '') + style.suffix
    if value < 0:
        return '(' + shown + ')' if style.parentheses else '-' + shown
    return shown


def sheet_info(stream):
    """Read manifest and workbook relationships only. Never load cells or shared strings for the picker."""
    reader = ExcelReader(stream, read_only=True, keep_links=False)
    with reader.archive:
        reader.read_manifest()
        reader.read_workbook()
        files = set(reader.valid_files)
        sheets = []
        names, targets = set(), set()
        for sheet in reader.parser.sheets:
            rel = reader.parser.rels[sheet.id]
            if 'chartsheet' in rel.Type:
                continue
            if (rel.TargetMode == 'External' or not rel.Type.endswith('/worksheet')
                    or rel.target not in files or rel.target in targets or not sheet.name
                    or len(sheet.name) > 255 or sheet.name.lower() in names):
                raise ValueError('Invalid workbook sheet reference.')
            names.add(sheet.name.lower())
            targets.add(rel.target)
            sheets.append({'name': sheet.name, 'state': sheet.state})
        if not sheets:
            raise ValueError('Workbook has no worksheets.')
        return sheets


def selected_sheets(workbook, *, diagnose=True):
    """Use exact names, including surrounding spaces. Never fall back from a stale selection."""
    from backend.parser import DocumentReadError

    sheets = workbook.worksheets
    chosen = source_sheet()
    if chosen:
        matching = [ws for ws in sheets if ws.title == chosen]
        if len(matching) != 1:
            raise DocumentReadError('The selected worksheet was not found in the source workbook. Select a worksheet and try again.')
        return matching

    visible = [ws for ws in sheets if ws.sheet_state == 'visible']
    if diagnose and len(visible) != len(sheets):
        notice('excel_hidden', hidden=sum(ws.sheet_state == 'hidden' for ws in sheets),
               very_hidden=sum(ws.sheet_state == 'veryHidden' for ws in sheets))
    if not visible:
        raise DocumentReadError('The Excel workbook has no visible worksheets. Select a worksheet explicitly.')
    return visible


def inspect_sheet(ws, *, include_merges=True, diagnose=True):
    """Reuse the merge scan to detect missing formula caches without opening a second workbook.

    ReadOnlyWorksheet in openpyxl 3.1 omits merged ranges. With data_only=True,
    a missing cached result also looks like an empty cell. Inspect the same sheet
    stream for formula and value nodes, keeping only counts and a few locations.
    """
    from backend.parser import DocumentReadError

    spans, samples = [], []
    merged = uncached = 0
    formula = cached = False
    with ws._get_source() as source:
        for _, element in iterparse(source):
            if diagnose and element.tag == _FORMULA:
                # Shared formula followers may have an empty <f/> element.
                formula = True
            elif diagnose and element.tag == _VALUE:
                cached = element.text is not None  # Zero and False both have a cached value.
            elif diagnose and element.tag == _CELL:
                if formula and not cached:
                    uncached += 1
                    location = element.get('r', '')
                    if len(samples) < 5 and re.fullmatch(r'[A-Z]{1,3}[1-9][0-9]{0,6}', location):
                        samples.append(location)
                formula = cached = False
            elif include_merges and element.tag == _MERGE:
                left, top, right, bottom = range_boundaries(element.attrib['ref'])
                if not (1 <= left <= right <= 16384 and 1 <= top <= bottom <= 1048576):
                    raise ValueError('Invalid merged cell range.')
                merged += (right - left + 1) * (bottom - top + 1)
                if merged > 100_000:
                    raise DocumentReadError('The Excel workbook contains too many merged cells. Unmerge large ranges and upload it again.')
                spans.append((left - 1, top - 1, right, bottom))
            element.clear()
    if uncached:
        notice('excel_uncached', sheet=ws.title, count=uncached, cells=samples)
    return spans, uncached
