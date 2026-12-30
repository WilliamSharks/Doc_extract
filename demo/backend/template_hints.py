"""Read template field names for extraction without filling a template."""

import json
import re

from fastapi import HTTPException

from backend import word_template


def word_template_headers(template_path) -> list[str]:
    """Collect Word targets in preview order before the source schema is known."""
    try:
        doc = word_template.load_template(template_path)
        word_template.check_headers(doc, allow_placeholders=True)
        names = word_template.field_targets(doc)

        # Empty sources keep the writer's conservative header detection. In
        # particular, pre-filled identifiers below a sparse header stay private.
        tables = []
        for table in doc.tables:
            target = word_template.detect_table(table, (), allow_unmatched=True)
            if target:
                tables.append((table, target))

        # A form may span several label/value tables, nested cells and shared
        # headers. Its literal labels do not constitute additional fields.
        if names and not any(target["mode"] == "placeholder_row" and target["header_row_index"] > 0
                             for _, target in tables):
            return names

        # A token in a detail row replaces the heading of its own column only.
        # The writer also excludes duplicate headings and protected cells.
        return list(dict.fromkeys(name for table, target in tables
                                  for name in word_template.table_targets(table, target)))
    except HTTPException as exc:
        if exc.status_code == 400:
            # An unsupported layout can still serve as a style reference.
            # Leave layout validation to the actual preview and fill requests.
            return []
        raise
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, OverflowError, RecursionError):
        raise HTTPException(422, word_template.UNREADABLE) from None


_FILL_ONLY = re.compile(r"(?:请|麻烦)?(?:帮我)?(?:按(?:照)?模板)?(?:智能|自动)?"
                        r"(?:填表|填充模板|填写表格|填充表格|填入模板|填写模板)[。！!]?")


def is_fill_only(task: str) -> bool:
    """Only a complete fill request can bypass interpretation of extra instructions."""
    return _FILL_ONLY.fullmatch(task) is not None


class TemplateInstruction(str):
    """Carry trusted column names through PDF policy and context suffixes."""
    def __new__(cls, text, headers=(), *, task=""):
        obj = super().__new__(cls, text)
        obj.headers = tuple(headers)
        # A suffix (e.g. a PDF policy or split context) may add constraints.
        # Only the unmodified, unambiguous form-filling task can be shortened.
        obj.fill_task = task if is_fill_only(task) else ""
        return obj

    def __add__(self, suffix):
        return TemplateInstruction(super().__add__(suffix), self.headers)


def template_hint(headers) -> str:
    """Optional field guidance shared by Word and Excel output templates."""
    names = list(dict.fromkeys(str(h).strip() for h in headers or () if h is not None and str(h).strip()))
    if not names:
        return ""
    return (
        "\n【输出模板字段】\n"
        f"{json.dumps(names, ensure_ascii=False)}\n"
        "按模板顺序用字段原名，另保留用户指定列及筛选、分组所需列（如日期、地区）。"
        "不得截断，禁止跨行拼接。无依据填空字符串，禁止编造。\n"
    )
