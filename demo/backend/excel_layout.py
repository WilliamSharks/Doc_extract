"""Source selection, value formats and bounded diagnostics for read-only Excel worksheets."""
from datetime import datetime, time
from decimal import Decimal
import re
from xml.etree.ElementTree import iterparse

from openpyxl.reader.excel import ExcelReader
from openpyxl.utils import range_boundaries
from openpyxl.xml.constants import SHEET_MAIN_NS

from backend.layout import notice, source_sheet


NO_CACHED_ROWS = ('No readable data rows found in the Excel workbook. Some formulas have no cached values. '
                  'Recalculate and save the workbook in Excel, then upload it again.')
_FORMULA, _VALUE, _CELL, _MERGE = (f'{{{SHEET_MAIN_NS}}}{tag}' for tag in ('f', 'v', 'c', 'mergeCell'))

# Only recognize complete, unambiguous single-section formats. Excel's
# conditional sections, scaling commas and locale directives use other rules.
_NUMBER = re.compile(
    r'(?P<prefix>"[\w .¥￥$€£-]{1,24}"|[¥￥$€£])?'
    r'(?P<integer>0{1,32}|#,##0)'
    r'(?:\.(?P<decimal>0{1,16}#{0,16}|#{1,16}))?'
    r'(?P<percent>%)?(?P<suffix>"[\w .¥￥$€£%-]{1,24}")?'
)


def percent_format(mask):
    """Only a real percent token scales a number, not a quoted percent sign."""
    return bool(mask and len(mask) <= 128 and (match := _NUMBER.fullmatch(mask)) and match['percent'])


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
    mask = cell.number_format or ''
    if len(mask) > 128 or not (match := _NUMBER.fullmatch(mask)):
        return value
    number = Decimal(str(value))
    if not number.is_finite():
        return value
    if match['percent']:
        # Shift the decimal point exactly, independent of binary float errors
        # and the caller's active decimal context.
        sign, digits, exponent = number.as_tuple()
        number = Decimal((sign, digits, exponent + 2))
    grouped = match['integer'] == '#,##0'
    whole, _, tail = format(number.copy_abs(), ',f' if grouped else 'f').partition('.')
    if not grouped:
        whole = whole.zfill(len(match['integer']))
    tail = tail.rstrip('0').ljust((match['decimal'] or '').count('0'), '0')
    prefix = (match['prefix'] or '').strip('"')
    suffix = (match['percent'] or '') + (match['suffix'] or '').strip('"')
    return ('-' if value < 0 else '') + prefix + whole + ('.' + tail if tail else '') + suffix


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
