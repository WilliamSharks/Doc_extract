"""
llm_gateway.py

A23 本地/云端大模型统一网关。
支持：
- DeepSeek / Kimi / OpenAI / Gemini 云端 API
- Ollama / LM Studio / vLLM / Xinference / 自定义 OpenAI-compatible 本地服务
- 通过服务端请求上下文传递配置引用；兼容读取旧编码配置

项目根目录的 llm_gateway.py 转发到本模块，统一入口 main:app 和解析模块共用此实现。
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import re
from uuid import uuid4
from typing import Any, Dict

from backend.local_config import read_model_settings
from backend import storage_errors
from backend.model_endpoint import InvalidModelConfig, MODEL_MAX_RETRIES, model_http_client, model_request_timeout, same_origin, validate_base_url
from openai import OpenAI

LLM_CONFIG_PREFIX = "__A23_LLM_CONFIG__:"
LLM_REF_PREFIX = "__A23_LLM_REF__:"
# FastAPI background tasks inherit the request context. Chunk threads receive an explicit copy.
_request_configs: ContextVar[dict] = ContextVar("a23_model_configs", default={})
LOCAL_PROVIDERS = {"ollama", "lmstudio", "vllm", "xinference", "custom", "local"}


def _private_api_key(config):
    key = config.get("api_key", "")
    if config.get("provider_type") == "local" and key in {"local", "lm-studio", "ollama"}:
        return ""
    return key


def redact_model_text(text: str, config: dict) -> str:
    if LLM_CONFIG_PREFIX in text:
        text = re.sub(r"__A23_LLM_CONFIG__:\s*[A-Za-z0-9_+/=\-]*", "[Configuration redacted]", text)
    api_key = _private_api_key(config)
    if api_key:
        escaped = json.dumps(api_key, ensure_ascii=False)[1:-1]
        text = text.replace(escaped, "[Redacted]").replace(api_key, "[Redacted]")
    return text


_PARSE_FAILED = "Parsing failed. Check the document and model settings."
# Only fixed, user-facing diagnostics may cross the task boundary. In particular,
# saved errors predate the current parser and may contain paths or provider bodies.
_TASK_MESSAGES = frozenset({
    "The Excel workbook exceeds the safe processing limit. Split it into smaller files and try again.",
    "The structured file exceeds the reading limit. Split it into smaller tables and retry.",
    storage_errors.FULL, storage_errors.READ_ONLY, storage_errors.BUSY, storage_errors.UNAVAILABLE,
    "Could not decode the text file. Save it as UTF-8 and upload it again.",
    "Could not read the Excel workbook. Check the file and upload it again.",
    "Could not read the Excel template. Check the file and upload it again.",
    "The selected worksheet was not found in the Excel template. Select a worksheet and try again.",
    "The Excel workbook contains too many merged cells. Unmerge large ranges and upload it again.",
    "No readable data rows found in the Excel workbook. Check the headers and data, then upload it again.",
    "Could not read the Office document. Check the file and upload it again.",
    "Could not read the Word document. Check the file and upload it again.",
    "The Word template is damaged or cannot be read. Save a new .docx copy and try again.",
    "The Word document has no readable content.",
    "Word tables exceed 8 levels. Flatten the tables and upload the document again.",
    "No readable Word content remains after excluding deleted text and comments. Check the revisions and upload the document again.",
    "The selected worksheet was not found in the source workbook. Select a worksheet and try again.",
    "The Excel workbook has no visible worksheets. Select a worksheet explicitly.",
    "No readable data rows found on visible worksheets. Hidden worksheets were skipped. Select a worksheet explicitly.",
    "No readable data rows found in the Excel workbook. Some formulas have no cached values. Recalculate and save the workbook in Excel, then upload it again.",
    "The expanded Office document exceeds the safety limit.",
    "The Excel template has no visible worksheets. Select a worksheet explicitly.",
    "Could not read the PDF. Check that it is valid and not password-protected, then upload it again.",
    "No readable text or tables found in the PDF. Run OCR on scanned pages and upload it again.",
    "Could not read the source file. Check the file and upload it again.",
    "No readable text found. Upload a document with selectable text.",
    "Unsupported file format.",
    "The model service request timed out.",
    "The model service request failed.",
    "The model service did not return a valid reply.",
    "The model returned an empty string.",
    "The model returned no data.",
    "The model returned invalid JSON twice. Try a more specific instruction.",
    "The model response was truncated. Increase the output limit or use smaller chunks.",
    "Could not parse JSON from the model response.",
    "Expected a JSON object or array.",
    "Expected field data.",
    "Expected row data.",
    "The cloud API key is missing.",
    "The model name is missing.",
    "No model name configured.",
    "The model service URL is missing.",
    "The model service URL is invalid or the host is not allowed.",
    "The primary parser failed and LangChain is unavailable.",
    "The primary parser failed and no API key is configured for LangChain.",
    "Parsing failed. Model settings are unavailable.",
    "The parser stopped unexpectedly. Retry extraction.",
    "Could not start the parser. Retry later.",
    "Daily model request budget reached.",
    "Daily model token budget reached.",
    "Invalid daily model budget configuration.",
    "Could not check model usage. Check the database.",
    "Could not record model usage. Check the database.",
})


def _public_error(value):
    if isinstance(value, str) and len(value) <= 256:
        value = value.removeprefix("[Document read error] ")
        if (value in _TASK_MESSAGES or re.fullmatch(r"Model service request failed \(HTTP [1-5][0-9]{2}\)\.", value)
                or re.fullmatch(r"Model request timed out for chunk [1-9][0-9]{0,5}\.", value)):
            return value
    return _PARSE_FAILED


def task_error_message(exc, engine):
    # Keep the worker signature, but never need credentials to sanitize failures.
    if failure := storage_errors.storage_error(exc):
        return failure.detail
    return _public_error(str(exc))


def public_task_result(raw, *, error=False):
    if not error:
        return redact_model_text(raw or "{}", {})
    from backend.file_storage import classify_error

    try:
        details = json.loads(raw) if isinstance(raw, str) and len(raw) <= 65536 else None
    except (ValueError, RecursionError):
        details = None
    if not isinstance(details, dict):
        details = {}
    safe = {"error": _public_error(details.get("error")), "error_category": classify_error(details)}
    if details.get("error_stage") == "background_parse":
        safe["error_stage"] = "background_parse"
    return json.dumps(safe)


def task_status_response(status, raw):
    """Only parsed and completed tasks may return their document payload."""
    if status in ("parsed", "completed"):
        return None
    if status == "queued":
        return {"status": "queued", "message": "Waiting for a parsing slot."}
    if status in ("uploaded", "processing"):
        return {"status": "processing", "message": "The model is processing the document. Please wait..."}
    if status == "cancelled":
        return {"status": "cancelled", "cancelled": True, "message": "Task stopped by the user."}
    if status in ("timed_out", "interrupted"):
        from backend.file_storage import TASK_TIMEOUT_MESSAGE
        message = (TASK_TIMEOUT_MESSAGE if status == "timed_out" else
                   "The service stopped before processing finished. Retry extraction.")
        return {"status": status, "message": message, "details": json.dumps({"code": status, "error": message})}
    return {"status": "error", "message": "Parsing failed", "details": public_task_result(raw, error=True)}


def task_result_json(result, engine):
    from backend.layout import with_notices

    result = with_notices(result)
    config = model_kwargs_from_engine(engine)
    key = _private_api_key(config)
    raw = json.dumps(result, ensure_ascii=False)
    if LLM_CONFIG_PREFIX not in raw and (not key or json.dumps(key, ensure_ascii=False)[1:-1] not in raw):
        return raw

    # Scrub string values and column names, preserving numbers and valid JSON escaping.
    def scrub(value):
        if isinstance(value, str):
            return redact_model_text(value, config)
        if isinstance(value, dict):
            return {scrub(k): scrub(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [scrub(v) for v in value]
        return value

    return json.dumps(scrub(result), ensure_ascii=False)


def clean_llm_text(value: Any, limit: int = 1000) -> str:
    text_value = str(value or "").strip()
    text_value = text_value.replace("\x00", "")
    return text_value[:limit]


def normalize_provider_name(provider: Any, provider_type: Any = "") -> str:
    provider_value = clean_llm_text(provider, 80).lower()
    provider_type_value = clean_llm_text(provider_type, 40).lower()

    aliases = {
        "deepseek api": "deepseek",
        "deepseek-api": "deepseek",
        "deepseek_chat": "deepseek",
        "kimi api": "kimi",
        "moonshot": "kimi",
        "moonshot api": "kimi",
        "openai": "openai_compatible",
        "openai compatible": "openai_compatible",
        "openai-compatible": "openai_compatible",
        "openai_compatible_api": "openai_compatible",
        "lm studio": "lmstudio",
        "lm-studio": "lmstudio",
        "lm_studio": "lmstudio",
        "ollama api": "ollama",
        "local": "local",
        "custom local": "custom",
    }
    if provider_value in aliases:
        return aliases[provider_value]
    if not provider_value and provider_type_value == "local":
        return "local"
    return provider_value or "deepseek"


# Each provider has one built-in endpoint and model. Environment prefixes are
# ordered from lower to higher priority within the legacy configuration.
_PROVIDER_DEFAULTS = {
    "deepseek": ("https://api.deepseek.com", "deepseek-chat"),
    "kimi": ("https://api.moonshot.cn/v1", "moonshot-v1-8k"),
    "openai_compatible": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.1-flash-lite"),
    "ollama": ("http://127.0.0.1:11434/v1", "qwen2.5:14b"),
    "lmstudio": ("http://127.0.0.1:1234/v1", "local-model"),
    "xinference": ("http://127.0.0.1:9997/v1", "qwen2.5-instruct"),
    "local": ("http://127.0.0.1:8000/v1", "local-model"),
}
_PROVIDER_ENV = {
    "deepseek": ("A23_DEEPSEEK", ("DEEPSEEK", "LANGCHAIN_DEEPSEEK")),
    "kimi": ("A23_KIMI", ("KIMI", "LANGCHAIN_KIMI")),
    "openai_compatible": ("A23_OPENAI", ("OPENAI",)),
    "gemini": (None, ()),  # Saved settings or explicitly selected A23_LLM fields only.
    "local": ("A23_LOCAL", ("LOCAL_LLM",)),
}
PROVIDER_LABELS = {
    "deepseek": "DeepSeek", "kimi": "Kimi", "openai_compatible": "OpenAI-compatible", "gemini": "Gemini",
    "local": "Local model", "ollama": "Ollama", "lmstudio": "LM Studio", "vllm": "vLLM",
    "xinference": "Xinference", "custom": "Custom local model",
}


def _provider_identity(provider_type, provider):
    kind = clean_llm_text(provider_type, 40).lower()
    name = normalize_provider_name(provider, kind)
    return kind or ("local" if name in LOCAL_PROVIDERS else "cloud"), name


def _active_env_provider(values):
    return _provider_identity(values.get("A23_ACTIVE_PROVIDER_TYPE") or values.get("A23_LLM_PROVIDER_TYPE"),
                              values.get("A23_ACTIVE_PROVIDER") or values.get("A23_LLM_PROVIDER"))


def _provider_bucket(kind, name):
    if kind == "local":
        return "local"
    return name if name in _PROVIDER_ENV and name != "local" else "deepseek"


def _env_fields(values, prefix):
    fields = {}
    for field, limit in (("base_url", 1000), ("model", 200), ("api_key", 2000)):
        value = values.get(f"{prefix}_{field.upper()}")
        if prefix == "OPENAI" and field == "model" and not value:
            value = values.get("OPENAI_API_MODEL")
        value = clean_llm_text(value, limit)
        if value:
            fields[field] = value
    return fields


def _environment_layers(values, kind, name):
    bucket = _provider_bucket(kind, name)
    prefix, legacy_prefixes = _PROVIDER_ENV[bucket]
    legacy = [_env_fields(values, item) for item in legacy_prefixes]
    managed = []
    if (kind, name) == _provider_identity(values.get("A23_LLM_PROVIDER_TYPE"), values.get("A23_LLM_PROVIDER")):
        managed.append(_env_fields(values, "A23_LLM"))
    if kind == "local":
        local_name = normalize_provider_name(values.get("A23_LOCAL_PROVIDER") or name, "local")
        if name == local_name:
            managed.append(_env_fields(values, prefix))
    elif prefix and name == bucket:
        managed.append(_env_fields(values, prefix))
    return legacy, managed


def _provider_values(kind, name, layers, *, local_placeholder=True):
    default_name = name if kind == "local" and name in LOCAL_PROVIDERS else _provider_bucket(kind, name)
    base, model = _PROVIDER_DEFAULTS.get(default_name, _PROVIDER_DEFAULTS["local"])
    config = {"provider_type": kind, "provider": name, "base_url": base, "model": model, "api_key": ""}
    for fields in layers:
        # An endpoint override can inherit a lower-priority credential only at the same origin.
        if fields.get("base_url") and config["api_key"] and not fields.get("api_key"):
            try:
                keep_key = same_origin(config["base_url"], fields["base_url"])
            except ValueError:
                keep_key = False
            if not keep_key:
                config["api_key"] = ""
        config.update(fields)
    if local_placeholder and kind == "local" and not config["api_key"]:
        config["api_key"] = {"lmstudio": "lm-studio", "ollama": "ollama"}.get(name, "local")
    return config


def _legacy_defaults(provider_type: Any, provider: Any) -> Dict[str, str]:
    kind, name = _provider_identity(provider_type, provider)
    legacy, _ = _environment_layers(os.environ, kind, name)
    return _provider_values(kind, name, legacy)


def _configured_values(kind, name, saved, *, local_placeholder):
    legacy, managed = _environment_layers(os.environ, kind, name)
    if saved.get("provider_type") == kind:
        managed.append(saved)
    allow_legacy_discovery = "A23_LLM_PROVIDER" not in os.environ and "A23_ACTIVE_PROVIDER" not in os.environ
    configured = any(managed) or (allow_legacy_discovery and any(legacy))
    return _provider_values(kind, name, [*legacy, *managed], local_placeholder=local_placeholder), configured


def default_llm_values(provider_type, provider):
    kind, name = _provider_identity(provider_type, provider)
    saved = read_model_settings().get("providers", {}).get(name, {})
    config, _ = _configured_values(kind, name, saved, local_placeholder=True)
    return config


def provider_settings():
    """Return the active configuration and only the providers actually configured."""
    values = os.environ
    active_type, active = _active_env_provider(values)
    old_type, old_name = _provider_identity(values.get("A23_LLM_PROVIDER_TYPE"), values.get("A23_LLM_PROVIDER"))
    local = values.get("A23_LOCAL_PROVIDER") or (active if active_type == "local" else None)
    local = normalize_provider_name(local or (old_name if old_type == "local" else "local"), "local")
    settings = read_model_settings()
    saved = settings.get("providers", {})
    providers = [("cloud", name) for name in _PROVIDER_ENV if name != "local"]
    providers.append(("local", local))
    if _env_fields(values, "A23_LLM"):
        providers.append((old_type, old_name))  # Older deployments allowed custom provider names here.
    providers.extend((config["provider_type"], name) for name, config in saved.items())
    configs = {}
    for kind, name in dict.fromkeys(providers):
        config, configured = _configured_values(kind, name, saved.get(name, {}), local_placeholder=False)
        if configured:
            configs[name] = config

    if settings.get("active"):
        active = settings["active"]
    elif active not in configs:
        active = next(iter(configs), None)
    return configs.get(active, {}), configs


@contextmanager
def model_config_scope():
    token = _request_configs.set({})
    try:
        yield
    finally:
        _request_configs.reset(token)


def _register_config(config: dict) -> str:
    ref = LLM_REF_PREFIX + uuid4().hex
    _request_configs.set({**_request_configs.get(), ref: _config_to_kwargs(config)})
    return ref


def decode_llm_config(engine_name: Any) -> Dict[str, Any] | None:
    text_value = str(engine_name or "").strip()
    if text_value.startswith(LLM_REF_PREFIX):
        config = _request_configs.get().get(text_value)
        if config is None:
            raise InvalidModelConfig("Invalid or expired model configuration reference.")
        return dict(config)
    if not text_value.startswith(LLM_CONFIG_PREFIX):
        return None
    encoded = text_value[len(LLM_CONFIG_PREFIX):].strip()
    try:
        from backend.api_security import JsonDepth
        if len(encoded) > 65536:
            raise ValueError
        padding = "=" * (-len(encoded) % 4)
        raw = base64.urlsafe_b64decode((encoded + padding).encode("ascii"))
        JsonDepth().feed(raw)
        parsed = json.loads(raw.decode("utf-8"))
        if isinstance(parsed, dict) and parsed:
            return parsed
    except (ValueError, RecursionError):
        pass
    raise InvalidModelConfig("Invalid legacy model configuration.")


def resolve_backend_engine(model: Any = "DeepSeek") -> str:
    """Validate before enqueueing. Convert legacy credentials to a request-local reference."""
    model_text = str(model or "DeepSeek").strip()
    if model_text.startswith(LLM_CONFIG_PREFIX):
        return _register_config(decode_llm_config(model_text))
    model_kwargs_from_engine(model_text)  # Reject invalid endpoints before queuing work.
    if model_text.startswith(LLM_REF_PREFIX):
        return model_text
    provider = normalize_provider_name(model_text)
    if provider in {"openai_compatible", "gemini"}:
        return provider
    lower = model_text.lower()
    return "Kimi" if ("kimi" in lower or "moonshot" in lower) else "DeepSeek"


def llm_config_to_kwargs(config: Dict[str, Any]) -> Dict[str, str]:
    """Public compatibility wrapper for normalizing a raw LLM configuration."""
    return _config_to_kwargs(dict(config or {}))


def encode_llm_config(
    legacy_model: Any = "DeepSeek",
    provider_type: Any = "",
    provider: Any = "",
    llm_model: Any = "",
    base_url: Any = "",
    api_key: Any = "",
) -> str:
    """Return an opaque reference for the existing single model argument."""
    has_new_config = any(str(v or "").strip() for v in (provider_type, provider, llm_model, base_url, api_key))
    if not has_new_config:
        return resolve_backend_engine(legacy_model)

    provider_type_value, provider_value = _provider_identity(provider_type, provider)
    model = llm_model
    if not model and not decode_llm_config(legacy_model) and normalize_provider_name(legacy_model) != provider_value:
        model = legacy_model
    return _register_config({
        "provider_type": provider_type_value, "provider": provider_value,
        "model": model, "base_url": base_url, "api_key": api_key,
    })


def encode_llm_config_from_dict(config: Dict[str, Any], legacy_model: Any = "DeepSeek") -> str:
    if not isinstance(config, dict) or not config:
        return resolve_backend_engine(legacy_model)
    return encode_llm_config(
        legacy_model=legacy_model,
        provider_type=config.get("provider_type") or "",
        provider=config.get("provider") or "",
        llm_model=config.get("llm_model") or config.get("model") or config.get("model_name") or "",
        base_url=config.get("base_url") or "",
        api_key=config.get("api_key") or "",
    )


def _saved_config_from_env() -> Dict[str, str]:
    settings = read_model_settings()
    active = settings.get("providers", {}).get(settings.get("active"))
    if active:
        return active
    selectors = ("A23_ACTIVE_PROVIDER", "A23_ACTIVE_PROVIDER_TYPE", "A23_LLM_PROVIDER", "A23_LLM_PROVIDER_TYPE")
    if not (any(os.getenv(key) for key in selectors) or _env_fields(os.environ, "A23_LLM")):
        return {}
    kind, name = _active_env_provider(os.environ)
    return {"provider_type": kind, "provider": name}


def _config_to_kwargs(config: Dict[str, Any]) -> Dict[str, str]:
    provider_type, provider = _provider_identity(config.get("provider_type"), config.get("provider"))

    defaults = default_llm_values(provider_type, provider)

    model = clean_llm_text(config.get("llm_model") or config.get("model") or config.get("model_name"), 200) or defaults["model"]
    base_url = validate_base_url(config.get("base_url") or defaults["base_url"], provider_type)
    if any(LLM_CONFIG_PREFIX.lower() in field.lower() for field in (provider, model, base_url)):
        raise InvalidModelConfig("Remove legacy configuration codes from the provider, model name, and service URL.")
    api_key = clean_llm_text(config.get("api_key"), 2000)
    if not api_key and defaults.get("api_key"):
        saved_base = validate_base_url(defaults["base_url"], provider_type)
        if same_origin(base_url, saved_base):
            api_key = defaults["api_key"]

    if provider_type == "local" and not api_key:
        api_key = "local"

    return {
        "provider_type": provider_type,
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "llm_model": model,
        "api_key": api_key,
    }


def model_kwargs_from_engine(engine: Any) -> Dict[str, str]:
    """Resolve a request-local reference, legacy encoding or plain provider name."""
    encoded_config = decode_llm_config(engine)
    if encoded_config:
        if str(engine).strip().startswith(LLM_REF_PREFIX):
            return encoded_config  # Already normalized and validated for this request.
        return _config_to_kwargs(encoded_config)

    text_engine = clean_llm_text(engine, 200)
    provider = normalize_provider_name(text_engine)

    # 旧模型选择器仍可使用服务端当前激活的供应商。
    saved = _saved_config_from_env()
    if saved:
        saved_provider = normalize_provider_name(saved.get("provider"), saved.get("provider_type"))
        if not text_engine or provider == saved_provider or text_engine.lower() in {"deepseek", "kimi"}:
            return _config_to_kwargs(saved)

    if provider in LOCAL_PROVIDERS:
        return _config_to_kwargs({"provider_type": "local", "provider": provider})

    return _config_to_kwargs({"provider_type": "cloud", "provider": _provider_bucket("cloud", provider)})


def table_model_kwargs(engine: Any) -> Dict[str, str]:
    """The legacy table editor accepts a provider, a config reference or a raw model name."""
    text = str(engine or "").strip()
    provider = normalize_provider_name(text)
    if text.startswith((LLM_REF_PREFIX, LLM_CONFIG_PREFIX)) or provider in _PROVIDER_ENV or provider in LOCAL_PROVIDERS:
        return model_kwargs_from_engine(text)
    lower = text.lower()
    if "kimi" in lower or "moonshot" in lower:
        return model_kwargs_from_engine("Kimi")
    if "deepseek" in lower:
        return model_kwargs_from_engine("DeepSeek")
    return llm_config_to_kwargs({"provider": "openai_compatible", "model": text})


def build_openai_client(engine: Any) -> tuple[OpenAI, Dict[str, str]]:
    config = model_kwargs_from_engine(engine)

    base_url = config.get("base_url") or ""
    model = config.get("model") or ""
    api_key = config.get("api_key") or ""

    if not base_url:
        raise RuntimeError("The model service URL is missing.")
    if not model:
        raise RuntimeError("The model name is missing.")

    if config.get("provider_type") != "local" and not api_key:
        raise RuntimeError("The cloud API key is missing.")

    if config.get("provider_type") == "local" and not api_key:
        api_key = "local"
        config["api_key"] = api_key

    client = OpenAI(api_key=api_key or "local", base_url=validate_base_url(base_url, config["provider_type"]),
                    http_client=model_http_client(config=config), timeout=model_request_timeout(), max_retries=MODEL_MAX_RETRIES)
    return client, config
