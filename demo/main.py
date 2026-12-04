# -*- coding: utf-8 -*-
"""A23 application entrypoint.

Run with::

    uvicorn main:app

The unified FastAPI application and legacy compatibility symbols live in
``backend.unified.application``.  This facade keeps existing imports working while
leaving the project root entrypoint intentionally small.
"""
from backend.unified import application as _impl

# Re-export all historical public/module-level compatibility names.  This includes
# app, main_excel/main_docx/main_pdf and excel_*/docx_*/pdf_* helpers used by older
# integrations and tests.
for _name in dir(_impl):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_impl, _name)


def __getattr__(name):
    return getattr(_impl, name)


def __dir__():
    return sorted(set(globals()) | set(dir(_impl)))


__all__ = [name for name in dir(_impl) if not name.startswith("_")]

del _name
