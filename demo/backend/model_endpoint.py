"""Policy shared by model probes, table editing, SDK and LangChain clients."""
import atexit
from contextlib import contextmanager
import hashlib
import hmac
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import ssl
import threading
from time import monotonic
from urllib.parse import urlsplit

import certifi
import httpx
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, DEFAULT_CONNECTION_LIMITS, DefaultHttpxClient

from backend.model_limits import first_parallel_attempt, send_with_limits

CLOUD_HOSTS = {'api.deepseek.com', 'api.moonshot.cn', 'api.moonshot.ai', 'api.openai.com',
               'generativelanguage.googleapis.com'}
LOOPBACK_HOSTS = {'localhost', '127.0.0.1', '::1'}
MODEL_MAX_RETRIES = 0


class InvalidModelConfig(ValueError):
    pass


class InvalidModelURL(InvalidModelConfig):
    pass


def validate_base_url(value, provider_type):
    url = str(value or '').strip().rstrip('/')
    invalid = InvalidModelURL('The model service URL is invalid or the host is not allowed.')
    if not url or len(url) > 1000 or re.search(r'[\s\\\x00-\x1f\x7f?#]', url):
        raise invalid
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise invalid from None
    if (parts.scheme not in {'http', 'https'} or not host or port == 0 or
            not re.fullmatch(r'(?:[A-Za-z0-9.-]+|\[::1\])(?::[0-9]+)?', parts.netloc)):
        raise invalid
    if provider_type == 'local':
        if host not in LOOPBACK_HOSTS:
            raise invalid
    else:
        allowed = CLOUD_HOSTS | {h.strip().lower() for h in os.getenv('A23_LLM_ALLOWED_HOSTS', '').split(',')}
        if provider_type != 'cloud' or host not in allowed or host in LOOPBACK_HOSTS:
            raise invalid
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise invalid
    return url


def chat_output_limit(config, tokens):
    """Keep legacy compatible servers on max_tokens, including local models."""
    official = urlsplit(config.get("base_url", "")).hostname == "api.openai.com"
    if official and config.get("model", "").startswith("gpt-5"):
        return {"max_completion_tokens": tokens}
    return {"max_tokens": tokens}


def same_origin(first, second):
    def origin(url):
        parts = urlsplit(url)
        return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80)
    return origin(first) == origin(second)


def _timeout_seconds(name, default):
    seconds = float(os.getenv(name, default))
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f'{name} must be a finite positive number.')
    return seconds


def model_request_timeout(*, probe=False):
    timeout = _timeout_seconds('LLM_REQUEST_TIMEOUT', 120)
    return min(timeout, _timeout_seconds('LLM_TEST_TIMEOUT', 30)) if probe else timeout


class ModelRequestError(RuntimeError):
    """Sanitized terminal failure. Repeating the call via another parser is unsafe."""

    def __init__(self, message, category):
        super().__init__(message)
        self.category = category


class _ModelClient(DefaultHttpxClient):
    lease = None

    def send(self, request, **kwargs):
        from backend.model_usage import request_model
        # All current model operations are buffered JSON calls. Hold admission
        # through the body read, including SDK and LangChain requests.
        send = super().send
        replayable = isinstance(request.stream, httpx.ByteStream) and not kwargs.get('stream')
        if self.lease:
            self.lease.reusable = False
        response = send_with_limits(lambda: send(request, **kwargs), replayable=replayable, model=request_model(request))
        if self.lease:
            self.lease.reusable = (replayable and response.is_success and response.is_stream_consumed)
            self.lease.last_reply = monotonic()
        return response


def _model_ssl_context(bundle=None):
    """Load HTTPX's trust_env=False roots into a fresh context for every transport."""
    # OpenSSL's cafile reader can be slow on Windows. Reading the same PEM in
    # Python also picks up replacements without caching a mutable SSLContext
    # (httpcore sets ALPN on it when opening a connection).
    path = certifi.where()
    if bundle is None:
        bundle = Path(path).read_bytes()
    count = bundle.count(b'-----BEGIN CERTIFICATE-----')
    # Empty cadata would silently load system roots. Keep the original file
    # loader for other formats, including trusted certificates and CRLs.
    if (count and bundle.isascii() and b'\0' not in bundle
            and count == bundle.count(b'-----BEGIN ') == bundle.count(b'-----END CERTIFICATE-----')):
        context = ssl.create_default_context(cadata=bundle.decode('ascii'))
        if context.cert_store_stats()['x509'] == count:
            return context
    return ssl.create_default_context(cafile=path)


# An idle entry owns only an HTTP transport, never an SDK client, HTTP headers,
# cookies, prompt, response or the credentials used to calculate its identity.
# Avoid borrowing sockets near a 30-second idle disconnect. The transport
# also checks the age at dispatch, after any wait for a model slot.
_IDLE_SECONDS = 15
_IDLE_LIMIT = 8
_SECRET = os.urandom(32)
_idle = []
_lock = threading.Lock()


def _keepalive_enabled():
    # The shipped environment template leaves settings blank.
    return (os.getenv('A23_MODEL_KEEPALIVE') or '1') == '1'


def _take_transport(key=None):
    expired = []
    found = None
    with _lock:
        now = monotonic()
        # Rotate healthy connections across small requests. Repeatedly taking
        # only the newest leaves the rest to expire before the next fan-out.
        # Prefer a fresher socket if the oldest is near the idle cutoff.
        candidate = None
        for entry in _idle[:]:
            since, identity, transport = entry
            if key is None or now - since >= _IDLE_SECONDS:
                _idle.remove(entry)
                expired.append(transport)
            elif identity == key and (candidate is None or now - candidate[0] >= _IDLE_SECONDS * .8):
                candidate = entry
        if candidate is not None:
            _idle.remove(candidate)
            found = candidate[2]
    for transport in expired:
        transport.close()
    return found


atexit.register(_take_transport)


class _CloudLease(httpx.BaseTransport):
    """Use an existing connection exclusively, with a fresh HTTP client on every lease."""

    def __init__(self, config, host):
        self.host = host
        self.reusable = False
        bundle = Path(certifi.where()).read_bytes()
        identity = json.dumps([os.getpid(), config['base_url'], config.get('provider'),
                               config.get('model'), config['api_key']], ensure_ascii=False).encode()
        self.key = (hmac.digest(_SECRET, identity, 'sha256'), hashlib.sha256(bundle).digest())
        self.transport = _take_transport(self.key)
        if self.transport is None:
            limits = httpx.Limits(max_keepalive_connections=1, keepalive_expiry=_IDLE_SECONDS)
            self.transport = httpx.HTTPTransport(verify=_model_ssl_context(bundle), retries=0,
                                                 trust_env=False, limits=limits)

    def handle_request(self, request):
        if request.url.scheme != 'https' or request.url.host != self.host or request.url.port not in (None, 443):
            raise InvalidModelURL('The model service URL is invalid or the host is not allowed.')
        # A stalled handshake can be retried by the normal gateway before any
        # body is sent. Do not shorten the read timeout for a busy model.
        timeout = request.extensions.get('timeout', {})
        cap = 3.0 if first_parallel_attempt() else 8.0
        if (timeout.get('connect') or 0) <= cap:
            return self.transport.handle_request(request)
        request.extensions['timeout'] = dict(timeout, connect=cap)
        try:
            return self.transport.handle_request(request)
        finally:
            # The gateway retries using the same request. Keep its normal
            # connection allowance after a failed first attempt.
            request.extensions['timeout'] = timeout

    def close(self):
        with _lock:
            item, self.transport = self.transport, None
            if item is None:
                return
            # A document can hold completed clients until its slowest chunk
            # finishes. That time is already part of the socket's idle age.
            if self.reusable and _keepalive_enabled() and monotonic() - self.last_reply < _IDLE_SECONDS:
                _idle.append((self.last_reply, self.key, item))
                _idle.sort(key=lambda entry: entry[0])
                item = _idle.pop(0)[2] if len(_idle) > _IDLE_LIMIT else None
        if item is not None:
            item.close()


def model_http_client(*, probe=False, config=None):
    timeout = model_request_timeout(probe=probe)
    lease = None
    if not probe and config and config.get('provider_type') == 'cloud' and config.get('api_key'):
        endpoint = urlsplit(config['base_url'])
        if not _keepalive_enabled():
            _take_transport()
        elif endpoint.scheme == 'https' and endpoint.hostname in CLOUD_HOSTS and endpoint.port in (None, 443):
            lease = _CloudLease(config, endpoint.hostname)
    transport = lease or httpx.HTTPTransport(verify=_model_ssl_context(), retries=MODEL_MAX_RETRIES,
                                             trust_env=False, limits=DEFAULT_CONNECTION_LIMITS)
    client = _ModelClient(timeout=timeout, transport=transport, follow_redirects=False, trust_env=False)
    client.lease = lease
    return client


@contextmanager
def model_request_errors():
    """Keep upstream diagnostics (which can echo credentials) out of task results and logs."""
    try:
        yield
    except (APITimeoutError, httpx.TimeoutException):
        raise TimeoutError('The model service request timed out.') from None
    except APIStatusError as exc:
        category = 'rate_limit' if exc.status_code == 429 else 'model'
        raise ModelRequestError(f'Model service request failed (HTTP {exc.status_code}).', category) from None
    except (APIConnectionError, httpx.TransportError) as exc:
        # OpenAI wraps exceptions raised by the custom HTTP client. Preserve
        # local budget denials so they never become network retries or fallbacks.
        if isinstance(exc.__cause__, ModelRequestError):
            raise exc.__cause__ from None
        # The SDK wraps a local deadline raised during admission in APIConnectionError.
        if isinstance(exc.__cause__, TimeoutError):
            raise TimeoutError('The model service request timed out.') from None
        raise ModelRequestError('The model service request failed.', 'network') from None
    except (APIError, httpx.HTTPError):
        raise ModelRequestError('The model service did not return a valid reply.', 'model') from None
