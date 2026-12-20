"""Stream only the selected table values, without task or document metadata."""
import csv
import errno
from contextlib import ExitStack, contextmanager
from io import StringIO
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, SpooledTemporaryFile
import unicodedata
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from backend.storage_errors import storage_error


SAVE_ERROR = "Could not save the output file. Check disk space and try again."
DOWNLOAD_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class SpooledDownload(StreamingResponse):
    """Send an already validated text report after releasing its database snapshot."""

    def __init__(self, stream, output, filename):
        self.stream = stream
        super().__init__(iter(lambda: stream.read(65536), ""),
                         media_type="text/csv" if output == "csv" else "application/json",
                         headers={**DOWNLOAD_HEADERS,
                                  "Content-Disposition": f'attachment; filename="{filename}.{output}"'})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


@contextmanager
def build_report(output, filename):
    """Close failed reports here. Only a finished report passes ownership to the response."""
    from backend.storage_cleanup import temp_dir

    with ExitStack() as cleanup:
        stream = cleanup.enter_context(SpooledTemporaryFile(
            max_size=2**20, mode="w+", encoding="utf-8", newline="", dir=temp_dir()))
        yield SpooledDownload(stream, output, filename)
        stream.seek(0)
        cleanup.pop_all()  # SpooledDownload closes it on completion or disconnect.


def download_url(filename):
    """Encode a single history filename, including literal # and % characters."""
    return "/download/" + quote(filename, safe="")


class _StagedWriter:
    """Let Office ZIP writers finish closing their archives after a failed write.

    Some writers only remove worksheet XML and close the ZIP on their normal
    return path. Remember the first I/O failure and never publish this stage.
    """

    def __init__(self, stream):
        self.stream = stream
        self.error = None

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def __iter__(self):
        return iter(self.stream)

    def write(self, data):
        if self.error is None:
            try:
                if self.stream.write(data) != len(data):
                    raise OSError(errno.EIO, 'Incomplete output write')
            except OSError as exc:
                self.error = exc
        return len(data)

    def seek(self, *args):
        if self.error is None:
            try:
                return self.stream.seek(*args)
            except OSError as exc:
                self.error = exc
        return 0

    def tell(self):
        return self.stream.tell() if self.error is None else 0

    def flush(self):
        if self.error is None:
            try:
                self.stream.flush()
            except OSError as exc:
                self.error = exc


@contextmanager
def atomic_output(path, *, failure_message=SAVE_ERROR):
    """Close the private temporary file before publishing a complete Office document."""
    target = Path(path)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w+b", dir=target.parent, prefix=".a23-write-", delete=False) as stream:
            temporary = Path(stream.name)
            writer = _StagedWriter(stream)
            yield writer
            writer.flush()
            if writer.error is not None:
                raise writer.error
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        temporary = None
    except OSError as exc:
        raise (storage_error(exc) or HTTPException(500, failure_message)) from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                # Keep the original failure. The private .a23-write- prefix
                # is excluded from downloads and eligible for later cleanup.
                pass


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


def _csv_cell(value):
    if isinstance(value, (list, dict)):
        return _json(value)
    # Inspect just the leading marks. Preserve both the original spelling and
    # native numbers, including negatives, when writing the CSV field.
    if isinstance(value, str):
        for char in value:
            if char in "\t\r\n":
                return "'" + value
            if char.isspace() or unicodedata.category(char) in {"Cc", "Cf"}:
                continue
            if unicodedata.normalize("NFKC", char) in {"=", "+", "-", "@", "−"}:
                return "'" + value
            break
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
        **DOWNLOAD_HEADERS,
    })
