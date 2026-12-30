"""Authenticate requests before FastAPI parses bodies on the unified and embedded apps."""
import hmac
import math
from ipaddress import ip_address
import os
import re
import secrets
import sqlite3
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from backend import extraction_cache
from backend.file_storage import max_batch_files, max_upload_bytes
from backend.local_config import access_token
from backend.llm_gateway import model_config_scope
from backend.model_endpoint import InvalidModelConfig
from backend.storage_errors import UNAVAILABLE, storage_error

LOCAL_SESSION_PATH = '/auth/local-session'
LOCAL_SESSION_COOKIE = 'a23_local_session'
EXPORT_SUMMARY_HEADER = 'X-A23-Export-Summary'
_LOCAL_AUTHORITY = re.compile(r'(localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?')
_TOO_LARGE = 'The upload exceeds the size limit.'
_JSON_MARK = re.compile(rb'\\.|\\\Z|["{}\[\]\x00]', re.DOTALL)


def max_json_bytes():
    value = os.getenv('A23_MAX_JSON_BYTES', '')
    if re.fullmatch(r'[0-9]{1,8}', value) and 1024 <= int(value) <= 64 * 1024 * 1024:
        return int(value)
    return 32 * 1024 * 1024


class JsonDepth:
    """Bound nesting before deserialization, including escapes split across ASGI chunks."""

    def __init__(self):
        self.depth = 0
        self.quoted = self.escape = False

    def feed(self, chunk):
        if not chunk:
            return
        start = int(self.escape)
        self.escape = False
        if b'\x00' in chunk:  # JSON on this API must be UTF-8.
            raise ValueError
        for match in _JSON_MARK.finditer(chunk, start):
            char = match[0]
            if char.startswith(b'\\'):
                if not self.quoted:
                    raise ValueError
                self.escape = len(char) == 1
            elif char == b'"':
                self.quoted = not self.quoted
            elif not self.quoted:
                self.depth += 1 if char in (b'[', b'{') else -1
                if not 0 <= self.depth <= 64:
                    raise ValueError


def checked_task_ids(ids):
    if len(ids) > 1000:
        raise HTTPException(413, 'Too many task IDs. Submit at most 1,000 at a time.')
    if any(not isinstance(key, str) or not key.strip() or len(key) > 255 for key in ids):
        raise HTTPException(400, 'Provide valid task_ids.')
    return ids


def validate_save(data, *, batch=False):
    """Keep malformed legacy /save payloads out of SQLite and later exports."""
    invalid = 'Invalid request parameters.'
    if batch:
        keys = data.get('task_ids', [])
        if not isinstance(keys, (list, str)):
            raise HTTPException(400, invalid)
        checked_task_ids(keys.split(',') if isinstance(keys, str) else keys)
        key = data.get('batch_id', '')
    else:
        key = data.get('task_id')
    if (not isinstance(key, str) or len(key) > 255 or not isinstance(data.get('user_requirement', ''), str)
            or not isinstance(data.get('fields', {}), dict) or not isinstance(data.get('columns', []), list)
            or not all(isinstance(c, str) for c in data.get('columns', []))
            or not isinstance(data.get('rows', []), list)
            # Null rows retain their original positions for partial template fills.
            or not all(row is None or isinstance(row, dict) for row in data.get('rows', []))):
        raise HTTPException(400, invalid)

    def check(value):
        if isinstance(value, dict):
            for field, item in value.items():
                check(field)
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        elif ((isinstance(value, float) and not math.isfinite(value))
              or (isinstance(value, str) and not value.isascii() and re.search(r'[\ud800-\udfff]', value))):
            raise HTTPException(400, invalid)
    check(data)


def _local_origin(scope, headers):
    client = scope.get('client')
    # Uvicorn sets port 0 if its proxy middleware substitutes a forwarded address.
    if not client or not client[1] or scope.get('scheme', 'http') != 'http':
        return None
    if any(name in headers for name in ('forwarded', 'x-forwarded-for', 'x-forwarded-host', 'x-forwarded-proto')):
        return None
    try:
        address = ip_address(client[0])  # IPv6 can include a socket zone ID, e.g. ::1%lo.
    except ValueError:
        return None
    if not (getattr(address, 'ipv4_mapped', None) or address).is_loopback:
        return None

    # Require the official host as well as the socket peer to prevent DNS rebinding.
    authority = _LOCAL_AUTHORITY.fullmatch(headers.get('host', '').lower())
    if not authority:
        return None
    host, port_text = authority.groups()
    port = int(port_text) if port_text else 80
    if not 0 < port <= 65535:
        return None
    origin = f'http://{host}' if port == 80 else f'http://{host}:{port}'
    if headers.get('origin', origin) != origin or headers.get('sec-fetch-site', 'same-origin') != 'same-origin':
        return None
    return origin


async def _unauthorized(scope, receive, send):
    response = JSONResponse({'detail': 'A valid access token is required.'}, status_code=401,
                            headers={'WWW-Authenticate': 'Bearer'})
    await response(scope, receive, send)


def _origins():
    origins = ['http://127.0.0.1:8000', 'http://localhost:8000']
    for item in os.getenv('A23_CORS_ORIGINS', '').split(','):
        origin = item.strip().rstrip('/')
        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError:
            continue
        if (parsed.scheme in {'http', 'https'} and parsed.hostname and parsed.username is None and port != 0
                and not (parsed.path or parsed.query or parsed.fragment or '*' in origin)):
            origins.append(origin)
    return origins


class APIAccessMiddleware:
    def __init__(self, app, token, local_sessions=False):
        self.app = app
        self.token = token.encode()
        self.local_sessions = local_sessions

    def _local_session_credential(self, scope, headers):
        origin = _local_origin(scope, headers)
        if origin is not None:
            return hmac.digest(self.token, f'a23-local-session/v1:{origin}'.encode(), 'sha256').hex()
        return None

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        with model_config_scope():
            return await self._http_request(scope, receive, send)

    async def _http_request(self, scope, receive, send):
        path = scope['path']
        if scope['method'] in {'GET', 'HEAD'} and path in {'/', '/index.html', '/favicon.ico', '/health'}:
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        cache_enabled = False

        async def send_private(message):
            if message['type'] == 'http.response.start':
                out = MutableHeaders(scope=message)
                out['Cache-Control'] = 'private, no-store'
                out['X-Content-Type-Options'] = 'nosniff'
                if cache_enabled:
                    out['X-A23-Extraction-Cache'] = '1'
                if 'Content-Disposition' in out:
                    out['Content-Security-Policy'] = "default-src 'none'; sandbox"
            await send(message)

        if any(len(headers.getlist(key)) > 1 for key in (
                'host', 'origin', 'sec-fetch-site', 'authorization', 'x-a23-token')):
            return await _unauthorized(scope, receive, send_private)
        if self.local_sessions and scope['method'] == 'GET' and path == LOCAL_SESSION_PATH:
            credential = self._local_session_credential(scope, headers)
            if credential is None:
                return await _unauthorized(scope, receive, send_private)
            scope.setdefault('state', {})['local_session_credential'] = credential
            return await self.app(scope, receive, send_private)

        scheme, _, bearer = headers.get('Authorization', '').partition(' ')
        supplied = bearer if scheme.lower() == 'bearer' else headers.get('X-A23-Token', '')
        identity = b'token:' + self.token
        if not secrets.compare_digest(supplied.encode(), self.token):
            cookie = Request(scope).cookies.get(LOCAL_SESSION_COOKIE, '') if self.local_sessions else ''
            credential = self._local_session_credential(scope, headers) if cookie else None
            if credential is None or not secrets.compare_digest(cookie.encode(), credential.encode()):
                return await _unauthorized(scope, receive, send_private)
            identity = b'local:' + credential.encode()

        # A service token can still be used for remote extraction. PDF files
        # from the offline workspace must never be processed on a remote host.
        pdf_tool = path == '/pdf-tools' or path.startswith('/pdf-tools/')
        if pdf_tool and _local_origin(scope, headers) is None:
            return await JSONResponse({'detail': 'Open PDF tools on the local computer.'}, 403)(
                scope, receive, send_private)

        # Custom revision/quality readers accept raw JSON irrespective of the declared MIME.
        mime = headers.get('content-type', '').partition(';')[0].lower().strip()
        raw_json = path.startswith('/results/') or path.endswith('/result/quality')
        multipart = mime == 'multipart/form-data' and not raw_json
        scanner = JsonDepth() if raw_json or not mime or mime == 'application/json' or mime.endswith('+json') else None
        slots = {'/llm/parse/batch': max_batch_files() + 1, '/learning/samples': 2}.get(path, 1)
        limit = slots * max_upload_bytes() + 1024 * 1024 if multipart else max_json_bytes()
        if multipart and pdf_tool:
            limit = min(64 * 1024 * 1024, max_batch_files() * max_upload_bytes()) + 1024 * 1024
        detail = _TOO_LARGE if multipart else 'The request body exceeds the size limit.'
        length = headers.get('content-length', '')
        if (len(headers.getlist('content-type')) > 1 or len(headers.getlist('content-length')) > 1
                or ('content-length' in headers and (not re.fullmatch('[0-9]{1,18}', length)
                                                     or 'transfer-encoding' in headers))):
            return await JSONResponse({'detail': 'Invalid request parameters.'}, 400)(scope, receive, send_private)
        if length and int(length) > limit:
            return await JSONResponse({'detail': detail}, 413)(scope, receive, send_private)
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            chunk = message.get('body', b'')
            received += len(chunk)
            if received > limit:
                if multipart:
                    # Starlette closes partially spooled files on MultiPartException.
                    raise MultiPartException(detail)
                raise HTTPException(413, detail)
            if scanner:
                try:
                    scanner.feed(chunk)
                except ValueError:
                    raise HTTPException(400, 'Invalid or excessively nested JSON.') from None
            return message

        if pdf_tool:
            return await self.app(scope, limited_receive, send_private)
        scopes = headers.getlist('x-a23-cache-scope')
        client_scope = headers.get('x-a23-cache-scope', '') if len(scopes) <= 1 else 'off'
        with extraction_cache.request_scope(identity, client_scope) as cache_enabled:
            return await self.app(scope, limited_receive, send_private)


def create_app(*, title, local_sessions=False, lifespan=None):
    app = FastAPI(title=title, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(APIAccessMiddleware, token=access_token(), local_sessions=local_sessions)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, exc):
        # FastAPI's default validation response includes the raw input and context.
        return JSONResponse({'detail': 'Invalid request parameters.'}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def request_error(request, exc):
        if exc.status_code == 400 and exc.detail == _TOO_LARGE:
            return JSONResponse({'detail': _TOO_LARGE}, status_code=413)
        # Writers may have wrapped a driver error in a generic 5xx response.
        # Preserve domain conflicts (especially revision and VACUUM HTTP 409).
        if exc.status_code >= 500 or (exc.status_code == 400 and exc.detail == 'There was an error parsing the body'):
            exc = storage_error(exc) or exc
        return await http_exception_handler(request, exc)

    @app.exception_handler(OSError)
    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(SQLAlchemyError)
    async def storage_failure(request, exc):
        failure = storage_error(exc)
        if failure is None:
            failure = HTTPException(500, UNAVAILABLE)
        return await http_exception_handler(request, failure)

    @app.exception_handler(InvalidModelConfig)
    async def invalid_model_config(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=400)

    app.add_middleware(CORSMiddleware, allow_origins=_origins(), allow_credentials=True,
                       allow_methods=['GET', 'HEAD', 'POST', 'DELETE', 'PUT', 'PATCH'],
                       allow_headers=['Authorization', 'X-A23-Token', 'Content-Type', 'X-A23-Preview'],
                       expose_headers=['Content-Disposition', EXPORT_SUMMARY_HEADER, 'X-A23-Stale-Index'])
    return app
