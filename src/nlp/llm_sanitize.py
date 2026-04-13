"""Разбор и очистка ответов LLM для показа пользователю (без псевдокода вызовов)."""

from __future__ import annotations

import re
from typing import Any

# Строка, похожая на вызов инструмента в тексте, а не через toolCalls API
_TECH_CALL_LINE = re.compile(
    r"^\s*\[?\s*(create_\w+|move_\w+|delete_\w+|update_\w+|add_\w+|multi_\w+)\s*\(",
    re.IGNORECASE,
)

# Псевдовызов в строке: имя_функции … ( — допускаем «•», **, пробелы между именем и (
_PSEUDO_TOOL_CALL = re.compile(
    r"(create_\w+|move_\w+|delete_\w+|update_\w+|add_\w+|multi_\w+|request_\w+).*\(",
    re.IGNORECASE,
)


def _normalize_smart_quotes(text: str) -> str:
    return (
        text.replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u201e", '"')
        .replace("\u201f", '"')
        .replace("\u00ab", '"')
        .replace("\u00bb", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
    )


def sanitize_llm_text_for_user(text: str) -> str:
    """Убирает строки с псевдовызовами create_card(...) / [create_card(...)] и т.п."""
    lines_out: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if _TECH_CALL_LINE.search(s):
            continue
        if re.match(r"^\[create_", s, re.IGNORECASE):
            continue
        if _PSEUDO_TOOL_CALL.search(s):
            continue
        lines_out.append(line.rstrip())
    out = "\n".join(lines_out).strip()
    return out if out else "Нужны уточнения по запросу."


def try_parse_verbose_create_card(text: str) -> dict[str, Any] | None:
    """
    Если модель вставила в текст строку create_card(title=\"…\", column=\"…\") без toolCalls,
    извлекаем поля для исполнителя.
    """
    normalized = _normalize_smart_quotes(text)
    m = re.search(
        r"\[?\s*create_card\s*\(\s*([^)]*)\s*\)\s*\]?",
        normalized,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return None
    inner = m.group(1)
    title: str | None = None
    column: str | None = None
    tm = re.search(r'title\s*=\s*"(.*?)"', inner, re.DOTALL)
    if not tm:
        tm = re.search(r"title\s*=\s*'(.*?)'", inner, re.DOTALL)
    if tm:
        title = tm.group(1).strip()
    cm = re.search(r'column\s*=\s*"(.*?)"', inner, re.DOTALL)
    if not cm:
        cm = re.search(r"column\s*=\s*'(.*?)'", inner, re.DOTALL)
    if cm:
        column = cm.group(1).strip() or None
    if not title:
        return None
    out: dict[str, Any] = {"action": "create_card", "title": title}
    if column:
        out["column"] = column
    return out
