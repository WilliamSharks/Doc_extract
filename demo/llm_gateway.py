"""Compatibility facade for legacy ``import llm_gateway`` callers.

The implementation lives in :mod:`backend.llm_gateway` so provider configuration
logic has a single source of truth. Both public and historical private helpers remain
available as module attributes for backwards compatibility.
"""
from backend import llm_gateway as _impl

for _name in dir(_impl):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_impl, _name)

__all__ = [name for name in dir(_impl) if not name.startswith("_")]

del _name
