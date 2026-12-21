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


def _spool():
    from backend.storage_cleanup import temp_dir

    return SpooledTemporaryFile(max_size=2**20, mode="w+", encoding="utf-8", newline="", dir=temp_dir())


@contextmanager
def build_report(output, filename):
    """Close failed reports here. Only a finished report passes ownership to the response."""
    with ExitStack() as cleanup:
        stream = cleanup.enter_context(_spool())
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


_AUDIT_LIMIT = 64 * 1024 * 1024
_AUDIT_FIELDS = ("currency", "as_of", "allocation", "grace_mode", "grace_days", "row", "rule",
                 "gross", "refund", "paid", "due", "unpaid", "overdue", "reason")
_AUDIT_COLUMNS = ("record", "version", "draft", *_AUDIT_FIELDS, "date", "net", "included", "due_date",
                  "deadline", "planned", "allocated", "balance", "holidays", "workdays",
                  "payment_row", "plan_row", "amount")


def _check_report_size(size):
    if size > _AUDIT_LIMIT:
        raise HTTPException(413, "The installment report exceeds 64 MiB. Split the ledger and try again.")


class _InstallmentReport:
    """Collect both views in one ledger pass, before sending any response bytes."""

    def __init__(self, response, entries, links, refunds):
        self.response, self.entries, self.links = response, entries, links
        self.staged = self.written = 0
        # FIFO balances become known only after the last receipt. Keep these
        # pairs for at most the ledger's bounded plan count, never whole rows.
        self.balances = {}
        self.refunds = refunds
        self.refund_offsets = {}

    def _append(self, spool, item):
        line = _json(item) + "\n"
        self.staged += len(line.encode("utf-8"))
        _check_report_size(self.staged)
        spool.write(line)

    def entry(self, item):
        self._append(self.entries, item)

    def link(self, item):
        self._append(self.links, item)

    def refund(self, row, values):
        self.refund_offsets[row] = self.refunds.tell()
        self._append(self.refunds, values)

    def plan(self, row, applied, balance):
        self.staged += len(applied) + len(balance)
        _check_report_size(self.staged)
        self.balances[row] = applied, balance

    def write(self, text):
        """Bound the final encoded output as well, including CSV quoting."""
        self.written += len(text.encode("utf-8"))
        _check_report_size(self.written)
        return self.response.stream.write(text)

    def _rows(self, stream):
        stream.seek(0)
        for line in stream:
            item = json.loads(line)
            if stream is self.entries and item["row"] in self.balances:
                item["allocated"], item["balance"] = self.balances.pop(item["row"])
            if stream is self.entries and item["row"] in self.refund_offsets:
                self.refunds.seek(self.refund_offsets.pop(item["row"]))
                item.update(json.loads(self.refunds.readline()))
            yield item

    @staticmethod
    def _csv_records(kind, item):
        parts = item.get("refund_splits")
        if not parts:
            yield kind, item
            return
        # Keep one entry per transaction and the legacy single-ID coordinate.
        # Separate records never repeat the refund total in an amount column.
        if item["refund_payment_row"] is None:
            yield kind, item
        for part in parts:
            values = dict(refund_amount=part["amount"], balance_before=part["before"], balance_after=part["after"],
                          requested_amount=part.get("requested"))
            if item["refund_payment_row"] is not None:
                yield kind, {**item, **values}
            else:
                yield "refund_split", dict(row=item["row"], refund_ref=part["payment_id"],
                                           refund_payment_row=part["payment_row"], **values)

    def finish(self, output, version, draft, audit):
        if audit["paid"] is None:
            # An invalid receipt late in the file can invalidate earlier entries.
            raise HTTPException(409, "Cannot export an incomplete installment breakdown. Check the ledger first.")
        summary = {key: audit[key] for key in _AUDIT_FIELDS}
        provenance = {key: audit[key] for key in ("source", "sha256", "snapshot_sha256", "snapshot_review_date",
                                                 "engine_version", "snapshot_engine_version")
                      if key in audit}
        if audit.get("targeted"):
            provenance["targeted"] = True
            provenance["refund_precision"] = audit["refund_precision"]
        summary.update(provenance)
        if output == "csv":
            self.write("\ufeff")
            writer = csv.writer(self, quoting=csv.QUOTE_ALL)
            columns = (*_AUDIT_COLUMNS, *provenance)
            if audit.get("targeted"):
                columns += ("payment_id", "refund_ref", "refund_payment_row",
                            "refund_amount", "balance_before", "balance_after", "requested_amount")
            writer.writerow(columns)
            common = {k: summary[k] for k in ("currency", "as_of", "allocation", "grace_mode", "grace_days", "rule")}
            common.update(version=version, draft=draft, **provenance)
            for kind, items in (("summary", (summary,)), ("entry", self._rows(self.entries)),
                                ("allocation", self._rows(self.links))):
                for item in items:
                    for record, detail in self._csv_records(kind, item):
                        row = dict(common, record=record, **detail)
                        writer.writerow(_csv_cell(_json(v) if isinstance(v, bool) else v)
                                        for v in map(row.get, columns))
        else:
            self.write('{"version":' + str(version) + ',"draft":' + _json(draft) + ',"audit":{')
            for key, value in summary.items():
                self.write(_json(key) + ":" + _json(value) + ",")
            self.write('"entries":[')
            for i, item in enumerate(self._rows(self.entries)):
                self.write(("," if i else "") + _json(item))
            self.write('],"allocations":[')
            for i, item in enumerate(self._rows(self.links)):
                self.write(("," if i else "") + _json(item))
            self.write("]}}")


@contextmanager
def installment_report(output):
    with (build_report(output, "Installment_Audit") as response, _spool() as entries,
          _spool() as links, _spool() as refunds):
        yield _InstallmentReport(response, entries, links, refunds)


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
