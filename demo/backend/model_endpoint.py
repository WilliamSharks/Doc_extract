"""Policy shared by model probes, table editing, SDK and LangChain clients."""
from contextlib import contextmanager
import ipaddress
import math
import os
import re
from urllib.parse import urlsplit

import httpx
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, DEFAULT_CONNECTION_LIMITS, DefaultHttpxClient

from backend.model_limits import send_with_limits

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
    def send(self, request, **kwargs):
        from backend.model_usage import request_model
        # All current model operations are buffered JSON calls. Hold admission
        # through the body read, including SDK and LangChain requests.
        send = super().send
        replayable = isinstance(request.stream, httpx.ByteStream) and not kwargs.get('stream')
        return send_with_limits(lambda: send(request, **kwargs), replayable=replayable, model=request_model(request))


def model_http_client(*, probe=False):
    timeout = model_request_timeout(probe=probe)
    transport = httpx.HTTPTransport(retries=MODEL_MAX_RETRIES, trust_env=False, limits=DEFAULT_CONNECTION_LIMITS)
    return _ModelClient(timeout=timeout, transport=transport, follow_redirects=False, trust_env=False)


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
