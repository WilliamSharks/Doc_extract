"""Authenticate requests before FastAPI parses bodies on the unified and embedded apps."""
import hmac
from ipaddress import ip_address
import os
import re
import secrets
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders

from backend.file_storage import max_batch_files, max_upload_bytes
from backend.local_config import access_token
from backend.llm_gateway import model_config_scope
from backend.model_endpoint import InvalidModelConfig

LOCAL_SESSION_PATH = '/auth/local-session'
LOCAL_SESSION_COOKIE = 'a23_local_session'
EXPORT_SUMMARY_HEADER = 'X-A23-Export-Summary'
_LOCAL_AUTHORITY = re.compile(r'(localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?')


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

        async def send_private(message):
            if message['type'] == 'http.response.start':
                MutableHeaders(scope=message)['Cache-Control'] = 'private, no-store'
            await send(message)

        if self.local_sessions and scope['method'] == 'GET' and path == LOCAL_SESSION_PATH:
            credential = self._local_session_credential(scope, headers)
            if credential is None:
                return await _unauthorized(scope, receive, send)
            scope.setdefault('state', {})['local_session_credential'] = credential
            return await self.app(scope, receive, send_private)

        scheme, _, bearer = headers.get('Authorization', '').partition(' ')
        supplied = bearer if scheme.lower() == 'bearer' else headers.get('X-A23-Token', '')
        send_response = send
        if not secrets.compare_digest(supplied.encode(), self.token):
            cookie = Request(scope).cookies.get(LOCAL_SESSION_COOKIE, '') if self.local_sessions else ''
            credential = self._local_session_credential(scope, headers) if cookie else None
            if credential is None or not secrets.compare_digest(cookie.encode(), credential.encode()):
                return await _unauthorized(scope, receive, send)
            send_response = send_private
        if not headers.get('content-type', '').lower().startswith('multipart/form-data'):
            return await self.app(scope, receive, send_response)

        # Bound spooling even for a chunked request with no Content-Length.
        slots = {'/llm/parse/batch': max_batch_files() + 1, '/learning/samples': 2}.get(path, 1)
        limit = slots * max_upload_bytes() + 1024 * 1024  # Allow space for form fields.
        length = headers.get('content-length', '')
        if length.isdecimal() and int(length) > limit:
            response = JSONResponse({'detail': 'The upload exceeds the size limit.'}, status_code=413)
            return await response(scope, receive, send_response)
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            received += len(message.get('body', b''))
            if received > limit:
                raise HTTPException(413, 'The upload exceeds the size limit.')
            return message

        return await self.app(scope, limited_receive, send_response)


def create_app(*, title, local_sessions=False, lifespan=None):
    app = FastAPI(title=title, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(APIAccessMiddleware, token=access_token(), local_sessions=local_sessions)

    @app.exception_handler(InvalidModelConfig)
    async def invalid_model_config(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=400)

    app.add_middleware(CORSMiddleware, allow_origins=_origins(), allow_credentials=True,
                       allow_methods=['GET', 'HEAD', 'POST', 'DELETE', 'PUT', 'PATCH'],
                       allow_headers=['Authorization', 'X-A23-Token', 'Content-Type', 'X-A23-Preview'],
                       expose_headers=['Content-Disposition', EXPORT_SUMMARY_HEADER])
    return app
