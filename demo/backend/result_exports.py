"""Stream only the selected table values, without task or document metadata."""
import csv
from io import StringIO
import json
import math
import re

from fastapi.responses import StreamingResponse


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def invalid_value(value):
    """Reject broken values before sending HTTP headers or a partial download."""
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, (dict, list)):
        try:
            _json(value).encode("utf-8")
        except (ValueError, RecursionError):
            return True
    return False


# Spreadsheet readers may discard leading spaces, format marks or a BOM.
# Protect strings including labels, while keeping native negative numbers numeric.
_FORMULA = re.compile(r"^[\s\ufeff\u200b-\u200f\u2060]*[=+\-@＝＋－＠\t\r\n]")


def _csv_cell(value):
    if isinstance(value, (list, dict)):
        return _json(value)
    if isinstance(value, str) and _FORMULA.match(value):
        return "'" + value
    return value


def _chunks(output, columns, tables):
    buffer = StringIO(newline="")
    if output == "csv":
        buffer.write("\ufeff")
        writer = csv.writer(buffer, quoting=csv.QUOTE_ALL)
        writer.writerow(map(_csv_cell, columns))
    else:
        buffer.write('{"columns":' + _json(columns) + ',"rows":[')
        first = True
    for labels, rows in tables:
        selected = set(labels)
        for row in rows:
            # An unselected key may still be a visible column in another task.
            values = (row.get(key) if key in selected else None for key in columns)
            if output == "csv":
                writer.writerow(map(_csv_cell, values))
            else:
                if not first:
                    buffer.write(",")
                first = False
                buffer.write(_json(dict(zip(columns, values))))
            if buffer.tell() >= 65536:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate()
    if output == "json":
        buffer.write("]}")
    if buffer.tell():
        yield buffer.getvalue()


def download(output, columns, tables, headers):
    media_type = {"csv": "text/csv", "json": "application/json"}[output]
    return StreamingResponse(_chunks(output, columns, tables), media_type=media_type, headers={
        **headers,
        "Content-Disposition": f'attachment; filename="Extraction_Results.{output}"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })
